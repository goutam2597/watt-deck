#!/usr/bin/env python3
"""
Watt Desk - local live PC power meter + DESCO bill calculator.

Standard library only. Serves the dashboard in public/, reads live sensor
samples from collector.ps1, detects the machine's hardware, and keeps
hourly/daily energy totals in data.json.

Run:  python server.py --open
"""

import atexit
import ctypes
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

BASE = Path(__file__).resolve().parent
PUBLIC = BASE / "public"
DATA_FILE = BASE / "data.json"

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "7777"))
HISTORY_MAX = 300
DATA_VERSION = 2
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# ---------------------------------------------------------------- helpers
def clamp01(value):
    return max(0.0, min(1.0, value))


def round1(value):
    return round(float(value) * 10) / 10.0


def round2(value):
    return round(float(value) * 100) / 100.0


def day_key(moment=None):
    return (moment or datetime.now()).strftime("%Y-%m-%d")


def hour_key(moment=None):
    return (moment or datetime.now()).strftime("%Y-%m-%dT%H")


def as_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- win32 / probes
class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def pc_uptime_sec():
    """Return Windows OS uptime in seconds via GetTickCount64, or 0."""
    if os.name != "nt":
        return 0.0
    try:
        fn = ctypes.windll.kernel32.GetTickCount64
        fn.restype = ctypes.c_ulonglong
        return fn() / 1000.0
    except Exception:
        return 0.0


def _pythonw_executable():
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pyw = exe.with_name("pythonw.exe")
        if pyw.exists():
            return str(pyw)
    return str(exe)


def get_autostart():
    if os.name != "nt":
        return False
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        ) as key:
            winreg.QueryValueEx(key, "WattDesk")
            return True
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_autostart(enabled):
    if os.name != "nt":
        return False
    import winreg
    run_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_path, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            cmd = f'"{_pythonw_executable()}" "{BASE / "server.py"}"'
            winreg.SetValueEx(key, "WattDesk", 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, "WattDesk")
            except FileNotFoundError:
                pass
    return get_autostart()


def _ft_value(ft):
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def system_times():
    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    )
    return _ft_value(idle), _ft_value(kernel) + _ft_value(user)


def memory_info():
    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    total = status.ullTotalPhys
    avail = status.ullAvailPhys
    used = total - avail
    return {
        "totalGB": round1(total / 1073741824),
        "usedGB": round1(used / 1073741824),
        "pct": round1(used / total * 100) if total else 0.0,
    }


def _winreg_get(path, name):
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return " ".join(str(value).split())
    except Exception:
        return ""


def _ps_json(script_name, timeout=30):
    """Run a PowerShell probe and return its JSON object, or None."""
    if os.name != "nt":
        return None
    script = BASE / script_name
    if not script.exists():
        return None
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creation_flags,
        )
        text = (proc.stdout or "").strip().lstrip("\ufeff")
        if not text:
            return None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        return json.loads(text)
    except Exception as exc:
        print(f"[watt] hardware probe failed: {exc}")
        return None


def cpu_name():
    return (
        _winreg_get(
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString"
        )
        or platform.processor()
        or "Unknown CPU"
    )


# ---------------------------------------------------------------- CPU model tables
# (regex, watts, cap multiplier). TDP is the sustained package rating most
# vendors publish; the multiplier accounts for PPT / PL2 short-term boost.
CPU_TDP = [
    # AMD Ryzen 9000 / 7000
    (r"9950x3d|9950x", 170, 1.35),
    (r"9900x3d|9900x", 120, 1.35),
    (r"9700x|9600x|9500f", 65, 1.35),
    (r"7950x3d|7950x", 170, 1.35),
    (r"7900x3d|7900x", 120, 1.35),
    (r"7800x3d", 120, 1.35),
    (r"7700x|7600x|7500f", 105, 1.35),
    # AMD Ryzen 5000 / 3000
    (r"5950x", 105, 1.35),
    (r"5900x|5900", 105, 1.35),
    (r"5800x3d|5800x", 105, 1.35),
    (r"5700x3d|5700x|5700g|5700", 65, 1.35),
    (r"5600x3d|5600x|5600g|5600gt|5600", 65, 1.35),
    (r"5500gt|5500", 65, 1.35),
    (r"3900x|3900xt", 105, 1.35),
    (r"3800x|3800xt|3700x|3700", 65, 1.35),
    (r"3600x|3600|3500", 65, 1.35),
    (r"3400g|3200g|3000g", 65, 1.35),
    (r"threadripper.*3990x|3990x", 280, 1.35),
    (r"threadripper", 250, 1.35),
    # Intel 14th / 13th / 12th gen
    (r"i9-14900k|i9-14900kf|i9-13900k|i9-13900kf|i9-13900ks", 125, 2.0),
    (r"i7-14700k|i7-13700k|i7-12700k|i5-13600k|i5-12600k", 125, 2.0),
    (r"i9-14900|i9-13900|i9-12900", 65, 1.4),
    (r"i7-14700|i7-13700|i7-12700", 65, 1.4),
    (r"i5-14600|i5-13600|i5-12600|i5-12400", 65, 1.4),
    # Intel 11th / 10th / 9th
    (r"i9-11900k|i9-11900kf|i9-10900k|i9-10900kf|i9-9900k", 125, 2.0),
    (r"i7-11700k|i7-10700k|i7-9700k", 125, 2.0),
    (r"i9-11900|i9-10900|i9-9900", 65, 1.4),
    (r"i7-11700|i7-10700|i7-9700", 65, 1.4),
    (r"i5-11600|i5-10600|i5-10400|i5-9600|i5-9400", 65, 1.4),
    (r"i3-", 60, 1.35),
    (r"xeon", 120, 1.3),
]


def short_cpu_name(name):
    text = " ".join(str(name or "Unknown CPU").split())
    text = re.sub(r"\s+with\s+Radeon.*$", "", text, flags=re.I)
    text = re.sub(r"\s+with\s+Intel.*Graphics$", "", text, flags=re.I)
    text = re.sub(r"\s+CPU\s+@.*$", "", text, flags=re.I)
    text = re.sub(r"\s+Processor$", "", text, flags=re.I)
    return text.strip()


def estimate_cpu(name, cores, threads, laptop):
    n = " ".join(str(name or "").lower().split())
    if laptop or re.search(
        r"\b(i[3579]-\d{4,5}(hx|hk|hs|h|p|u|y)|ryzen\s+\d\s+\d{3,4}(hx|hs|h|u|c|e))\b",
        n,
    ):
        if re.search(r"\bhx\b|\bhx\s", n):
            return 55, 1.35
        if re.search(r"\bhs\b|\bhs\s", n):
            return 35, 1.35
        if re.search(r"\bh\b|\bh\s", n):
            return 45, 1.35
        if re.search(r"\bp\b|\bp\s", n):
            return 28, 1.35
        if re.search(r"\bu\b|\bu\s", n):
            return 15, 1.35
        if re.search(r"\by\b|\by\s|\bn\b|\bn\s", n):
            return 9, 1.35
        return 28, 1.3

    for pattern, watts, mult in CPU_TDP:
        if re.search(pattern, n):
            return watts, mult

    # Unknown desktop CPU: infer from core count.
    if "threadripper" in n:
        return 250, 1.35
    if cores >= 20:
        return 150, 1.35
    if cores >= 14:
        return 125, 1.35
    if cores >= 10:
        return 95, 1.35
    if cores >= 6:
        return 65, 1.35
    return 65, 1.3


# ---------------------------------------------------------------- GPU tables
GPU_TDP = [
    # NVIDIA RTX 50 / 40 / 30
    (r"rtx\s*5090", 575), (r"rtx\s*5080", 360),
    (r"rtx\s*5070\s*ti", 300), (r"rtx\s*5070", 250),
    (r"rtx\s*5060\s*ti", 180), (r"rtx\s*5060", 145),
    (r"rtx\s*4090", 450), (r"rtx\s*4080", 320),
    (r"rtx\s*4070\s*ti", 285), (r"rtx\s*4070\s*super", 220), (r"rtx\s*4070", 200),
    (r"rtx\s*4060\s*ti", 160), (r"rtx\s*4060", 115),
    (r"rtx\s*3090", 350), (r"rtx\s*3080", 320), (r"rtx\s*3070", 220),
    (r"rtx\s*3060\s*ti", 200), (r"rtx\s*3060", 170), (r"rtx\s*3050", 130),
    # NVIDIA RTX 20 / GTX 16 / GTX 10
    (r"rtx\s*2080\s*ti", 250), (r"rtx\s*2080", 215), (r"rtx\s*2070", 175),
    (r"rtx\s*2060", 160),
    (r"gtx\s*1660\s*ti", 120), (r"gtx\s*1660\s*super", 125), (r"gtx\s*1660", 120),
    (r"gtx\s*1650\s*super", 100), (r"gtx\s*1650", 75),
    (r"gtx\s*1080\s*ti", 250), (r"gtx\s*1080", 180), (r"gtx\s*1070\s*ti", 180),
    (r"gtx\s*1070", 150), (r"gtx\s*1060", 120), (r"gtx\s*1050\s*ti", 75),
    # AMD RX 9000 / 7000 / 6000 / 5000
    (r"rx\s*9070\s*xt", 304), (r"rx\s*9070", 220), (r"rx\s*9060\s*xt", 160),
    (r"rx\s*7900\s*xtx", 355), (r"rx\s*7900\s*xt", 315), (r"rx\s*7800\s*xt", 263),
    (r"rx\s*7700\s*xt", 245), (r"rx\s*7600", 165),
    (r"rx\s*6950\s*xt", 335), (r"rx\s*6900\s*xt", 300), (r"rx\s*6800\s*xt", 300),
    (r"rx\s*6800", 250), (r"rx\s*6700\s*xt", 230), (r"rx\s*6700", 175),
    (r"rx\s*6600\s*xt", 160), (r"rx\s*6600", 132), (r"rx\s*6500\s*xt", 100),
    (r"rx\s*5700\s*xt", 225), (r"rx\s*5700", 180), (r"rx\s*5600\s*xt", 150),
    (r"rx\s*5500\s*xt", 130), (r"rx\s*580\b", 185), (r"rx\s*570\b", 150),
    (r"rx\s*480\b", 150),
    # Intel Arc
    (r"arc\s*a770", 225), (r"arc\s*a750", 225), (r"arc\s*a580", 185),
    (r"arc\s*a380", 75), (r"arc\s*b580", 190), (r"arc\s*b570", 150),
    # Workstation
    (r"quadro\s*rtx", 160), (r"quadro", 120), (r"tesla", 250),
]

VIRTUAL_GPU_TERMS = (
    "microsoft basic", "remote display", "virtual display", "parsec",
    "spacedesk", "mumu", "bluestacks", "virtualbox", "vmware",
)


def _normalize_gpu_name(name):
    n = str(name or "").lower()
    n = re.sub(r"[®™©]", " ", n)
    n = re.sub(r"\(tm\)|\(r\)|\(c\)", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def classify_gpu(raw, laptop):
    name = " ".join(str(raw.get("name") or "").split())
    if not name:
        return None
    n = _normalize_gpu_name(name)
    if any(term in n for term in VIRTUAL_GPU_TERMS):
        return None

    integrated = any(
        term in n
        for term in (
            "intel uhd", "intel hd", "iris", "radeon graphics",
            "radeon vega", "vega graphics", "radeon 780m", "radeon 760m",
            "radeon 740m", "radeon 680m", "radeon 660m", "adreno",
            "qualcomm", "apple m",
        )
    )
    if re.search(r"\brx\s*\d", n) or "radeon pro" in n or "firepro" in n:
        integrated = False
    if "geforce" in n or "quadro" in n or "tesla" in n or "nvidia" in n:
        integrated = False
    if "arc" in n:
        integrated = not bool(re.search(r"arc\s*[ab]\d{3}", n))

    driver = " ".join(str(raw.get("driver") or "").split())
    if integrated:
        return {
            "name": name,
            "type": "integrated",
            "vramGB": None,
            "tdpW": None,
            "idleW": None,
            "driver": driver,
        }

    tdp = None
    for pattern, watts in GPU_TDP:
        if re.search(pattern, n):
            tdp = watts
            break
    vram = as_float(raw.get("vramGB"), 0)
    if vram > 64 or vram < 0.5:
        vram = 0
    if tdp is None:
        if vram >= 16:
            tdp = 300
        elif vram >= 12:
            tdp = 250
        elif vram >= 8:
            tdp = 180
        elif vram >= 6:
            tdp = 140
        elif vram >= 4:
            tdp = 100
        elif "rtx" in n or "rx" in n or "arc" in n:
            tdp = 150
        else:
            tdp = 75
    idle = max(5.0, round1(tdp * 0.06))
    return {
        "name": name,
        "type": "discrete",
        "vramGB": round1(vram) if vram else None,
        "tdpW": tdp,
        "idleW": idle,
        "driver": driver,
    }


# ---------------------------------------------------------------- hardware assembly
MEMORY_TYPES = {
    20: "DDR", 21: "DDR2", 24: "DDR3", 26: "DDR4", 27: "LPDDR",
    28: "LPDDR2", 29: "LPDDR3", 30: "LPDDR4", 34: "DDR5", 35: "LPDDR5",
}
CHASSIS_LABELS = {
    3: "Desktop", 4: "Desktop", 5: "Desktop", 6: "Desktop", 7: "Desktop",
    8: "Portable", 9: "Laptop", 10: "Notebook", 14: "Sub-notebook",
    30: "Tablet", 31: "Convertible", 32: "Detachable", 35: "Mini PC",
    36: "Stick PC",
}


def _short_vendor(value):
    text = " ".join(str(value or "").split())
    replacements = {
        "Micro-Star International Co., Ltd.": "MSI",
        "Micro-Star International Co., Ltd": "MSI",
        "ASUSTeK COMPUTER INC.": "ASUS",
        "ASUSTeK Computer Inc.": "ASUS",
        "Gigabyte Technology Co., Ltd.": "Gigabyte",
        "Gigabyte Technology Co., Ltd": "Gigabyte",
        "Hewlett-Packard": "HP",
        "Dell Inc.": "Dell",
        "LENOVO": "Lenovo",
        "To be filled by O.E.M.": "",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text.strip(" ,")


def _ram_watts(total_gb, mem_type, laptop):
    if total_gb <= 0:
        return 4.0
    mtype = str(mem_type or "").upper()
    if "DDR5" in mtype:
        per_gb = 0.28
    elif "DDR4" in mtype:
        per_gb = 0.18
    elif "DDR3" in mtype:
        per_gb = 0.20
    elif "LPDDR" in mtype:
        per_gb = 0.10
    else:
        per_gb = 0.15 if laptop else 0.18
    return round1(max(2.0, min(40.0, total_gb * per_gb)))


def _storage_watts(disks, laptop):
    idle = active = 0.0
    for disk in disks:
        media = str(disk.get("media") or "").upper()
        bus = str(disk.get("bus") or "").upper()
        name = str(disk.get("name") or "").upper()
        blob = f"{media} {bus} {name}"
        if "NVME" in blob:
            idle += 1.0
            active += 3.0
        elif "SSD" in blob:
            idle += 0.6
            active += 1.5
        elif "HDD" in blob or "WD" in blob or "SEAGATE" in blob or "TOSHIBA" in blob:
            idle += 3.0
            active += 4.0
        else:
            idle += 1.0
            active += 2.0
    if not disks:
        idle, active = (3.0, 4.0) if laptop else (5.0, 7.0)
    return round1(idle), round1(active)


def _fallback_hardware():
    """Basic information available without PowerShell/CIM."""
    name = cpu_name()
    mem = memory_info()
    os_caption = ""
    if hasattr(sys, "getwindowsversion"):
        ver = sys.getwindowsversion()
        os_caption = f"Windows {ver.major}.{ver.build}"
    else:
        os_caption = platform.platform()
    return {
        "cpu": {
            "name": name,
            "manufacturer": "AMD" if "amd" in name.lower() else "Intel" if "intel" in name.lower() else "",
            "cores": max(1, (os.cpu_count() or 2) // 2),
            "threads": os.cpu_count() or 0,
            "maxClockMHz": 0,
            "socket": "",
            "l3KB": 0,
        },
        "system": {
            "manufacturer": "",
            "model": "",
            "totalGB": mem["totalGB"],
            "pcType": 0,
            "chassisTypes": [3],
            "hasBattery": False,
            "batteryName": "",
        },
        "board": {
            "manufacturer": _winreg_get(r"HARDWARE\DESCRIPTION\System\BIOS", "BaseBoardManufacturer"),
            "product": _winreg_get(r"HARDWARE\DESCRIPTION\System\BIOS", "BaseBoardProduct"),
            "version": "",
        },
        "bios": {
            "version": _winreg_get(r"HARDWARE\DESCRIPTION\System\BIOS", "BIOSVersion"),
            "date": _winreg_get(r"HARDWARE\DESCRIPTION\System\BIOS", "BIOSReleaseDate"),
        },
        "os": {"caption": os_caption, "version": "", "build": "", "arch": ""},
        "memory": [],
        "gpus": [],
        "disks": [],
    }


def build_system():
    hw = _ps_json("hardware.ps1") or _fallback_hardware()
    cpu_raw = hw.get("cpu") or {}
    sys_raw = hw.get("system") or {}

    name = " ".join(str(cpu_raw.get("name") or cpu_name()).split())
    cores = int(cpu_raw.get("cores") or 0) or max(1, (os.cpu_count() or 2) // 2)
    threads = int(cpu_raw.get("threads") or 0) or (os.cpu_count() or cores)
    max_clock = int(cpu_raw.get("maxClockMHz") or 0)
    socket = " ".join(str(cpu_raw.get("socket") or "").split())

    chassis_types = []
    for value in sys_raw.get("chassisTypes") or []:
        try:
            chassis_types.append(int(value))
        except (TypeError, ValueError):
            pass
    pc_type = int(sys_raw.get("pcType") or 0)
    has_battery = bool(sys_raw.get("hasBattery"))
    laptop = pc_type == 2 or any(c in {8, 9, 10, 14, 30, 31, 32} for c in chassis_types) or has_battery
    chassis = CHASSIS_LABELS.get(chassis_types[0] if chassis_types else 3, "Desktop")
    if laptop and chassis == "Desktop":
        chassis = "Laptop"

    modules = hw.get("memory") or []
    total_gb = 0.0
    for mod in modules:
        total_gb += as_float(mod.get("capacityGB"))
    if total_gb <= 0:
        total_gb = as_float(sys_raw.get("totalGB")) or memory_info()["totalGB"]
    mem_types = [MEMORY_TYPES.get(int(m.get("smbiosType") or 0), "") for m in modules]
    mem_type = next((t for t in mem_types if t), "Unknown")
    speeds = [int(m.get("configuredMHz") or m.get("speedMHz") or 0) for m in modules]
    mem_speed = max(speeds) if speeds else 0

    gpus = []
    for raw in hw.get("gpus") or []:
        info = classify_gpu(raw, laptop)
        if info:
            gpus.append(info)
    if not gpus:
        cpu_l = name.lower()
        if "radeon" in cpu_l:
            gpus.append({
                "name": "AMD Radeon integrated graphics", "type": "integrated",
                "vramGB": None, "tdpW": None, "idleW": None, "driver": "",
            })
        elif "intel" in cpu_l:
            gpus.append({
                "name": "Intel integrated graphics", "type": "integrated",
                "vramGB": None, "tdpW": None, "idleW": None, "driver": "",
            })

    disks = []
    for raw in hw.get("disks") or []:
        disk_name = " ".join(str(raw.get("name") or "").split())
        if not disk_name:
            continue
        media = str(raw.get("media") or "").upper()
        bus = str(raw.get("bus") or "").upper()
        blob = f"{media} {bus} {disk_name}".upper()
        if "NVME" in blob:
            media, bus = "SSD", "NVMe"
        elif "SSD" in blob:
            media = "SSD"
            bus = "SATA" if "SATA" in blob else bus
        elif "HDD" in blob or "WD" in blob or "SEAGATE" in blob or "TOSHIBA" in blob:
            media, bus = "HDD", "SATA" if "SATA" in blob else bus
        else:
            media = media.title() if media else "Drive"
        disks.append({
            "name": disk_name,
            "sizeGB": round1(as_float(raw.get("sizeGB"))),
            "media": media,
            "bus": bus,
        })

    board_mfr = _short_vendor((hw.get("board") or {}).get("manufacturer"))
    board_product = " ".join(str((hw.get("board") or {}).get("product") or "").split())
    board = " ".join(part for part in (board_mfr, board_product) if part).strip()
    bios = " ".join(str((hw.get("bios") or {}).get("version") or "").split())
    os_caption = " ".join(str((hw.get("os") or {}).get("caption") or "").split())
    os_caption = os_caption.replace("Microsoft ", "") or platform.platform()

    tdp, cap_mult = estimate_cpu(name, cores, threads, laptop)
    cpu_cap = min(500.0, max(15.0, tdp * cap_mult))
    cpu_idle = max(2.5, round1(tdp * 0.15)) if not laptop else max(1.5, round1(tdp * 0.12))
    has_igpu = any(g["type"] == "integrated" for g in gpus)
    igpu_gain = round1(min(25.0, tdp * 0.20)) if has_igpu else 0.0
    ram_w = _ram_watts(total_gb, mem_type, laptop)
    storage_idle, storage_active = _storage_watts(disks, laptop)
    board_w = 5.0 if laptop else 10.0
    default_eff = 0.88 if laptop else 0.85
    gpu_tdp = sum(g["tdpW"] or 0 for g in gpus if g["type"] == "discrete")
    gpu_idle = sum(g["idleW"] or 0 for g in gpus if g["type"] == "discrete")

    max_dc = cpu_cap + gpu_tdp + ram_w + storage_idle + storage_active + board_w
    max_wall = max_dc / default_eff

    model = {
        "cpuTdpW": tdp,
        "cpuIdleW": cpu_idle,
        "cpuGainW": round1(max(1.0, cpu_cap - cpu_idle)),
        "igpuGainW": igpu_gain,
        "cpuCapW": round1(cpu_cap),
        "ramW": ram_w,
        "storageIdleW": storage_idle,
        "storageActiveW": storage_active,
        "boardW": board_w,
        "defaultPsuEff": default_eff,
        "gpuTdpW": gpu_tdp,
        "gpuIdleW": gpu_idle,
        "gpus": [
            {"name": g["name"], "type": g["type"], "tdpW": g["tdpW"], "idleW": g["idleW"]}
            for g in gpus
        ],
        "cpuName": name,
        "cpuShort": short_cpu_name(name),
    }

    system = {
        "host": os.environ.get("COMPUTERNAME", "PC"),
        "cpu": name,
        "cpuShort": short_cpu_name(name),
        "cores": cores,
        "threads": threads,
        "baseGHz": round1(max_clock / 1000) if max_clock else 0,
        "socket": socket,
        "tdpW": tdp,
        "gpu": " + ".join(g["name"] for g in gpus) if gpus else "Unknown graphics",
        "gpus": gpus,
        "memGB": round1(total_gb),
        "memType": mem_type,
        "memSpeed": mem_speed,
        "memModules": len(modules),
        "board": board or "Unknown motherboard",
        "bios": bios,
        "os": os_caption,
        "platform": (
            f"Windows {sys.getwindowsversion().major}.{sys.getwindowsversion().build}"
            if hasattr(sys, "getwindowsversion")
            else sys.platform
        ),
        "chassis": chassis,
        "laptop": laptop,
        "disks": disks,
        "maxDcW": round1(max_dc),
        "maxWallW": round1(max_wall),
        "defaultPsuEff": default_eff,
    }
    return system, model


SYSTEM, MODEL = build_system()


# ---------------------------------------------------------------- power model
def estimate_dc(load, rapl_w=None):
    cu = clamp01(load["cpu"] / 100.0)
    gu = clamp01(load["gpu"] / 100.0)
    du = clamp01(load["disk"] / 100.0)

    cpu_source = "model"
    if rapl_w is not None and 0.1 <= rapl_w <= 2000.0:
        cpu = min(MODEL["cpuCapW"] * 1.25, rapl_w)
        cpu_source = "rapl"
    else:
        cpu = min(
            MODEL["cpuCapW"],
            MODEL["cpuIdleW"]
            + MODEL["cpuGainW"] * (cu ** 1.15)
            + MODEL["igpuGainW"] * (gu ** 1.4),
        )

    gpu = 0.0
    discrete = [g for g in MODEL["gpus"] if g.get("type") == "discrete"]
    if discrete:
        share = 1.0 / len(discrete)
        for card in discrete:
            tdp = as_float(card.get("tdpW"))
            idle = as_float(card.get("idleW"))
            util = clamp01(gu * share)
            gpu += min(tdp * 1.05, idle + max(0.0, tdp - idle) * (util ** 1.15))

    storage = MODEL["storageIdleW"] + MODEL["storageActiveW"] * du
    total = cpu + gpu + MODEL["ramW"] + storage + MODEL["boardW"]
    return {
        "cpu": round1(cpu),
        "gpu": round1(gpu),
        "ram": round1(MODEL["ramW"]),
        "storage": round1(storage),
        "board": round1(MODEL["boardW"]),
        "total": round1(total),
        "cpuSource": cpu_source,
    }


def _reconcile_record(wh, active, peak):
    """Keep energy, active seconds and peak draw mutually consistent.

    Older builds stored only energy, so active time can be missing. Infer it
    from the recorded peak (or a sane 60 W) instead of showing an average that
    is higher than the peak.
    """
    wh = max(0.0, as_float(wh))
    active = max(0.0, as_float(active))
    peak = max(0.0, as_float(peak))
    if wh > 0:
        reference = peak if peak > 1.0 else 60.0
        needed = wh / reference * 3600.0
        if active < needed:
            active = needed
        if peak <= 1.0:
            peak = reference
    return {"wh": wh, "active": active, "peak": peak}


def _normalize_records(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        if isinstance(value, (int, float)):
            record = _reconcile_record(float(value), 0.0, 0.0)
        elif isinstance(value, dict):
            record = _reconcile_record(
                value.get("wh", value.get("dcWh", 0)),
                value.get("active", value.get("activeSec", 0)),
                value.get("peak", value.get("peakDcW", 0)),
            )
        else:
            continue
        out[str(key)] = record
    return out


# ---------------------------------------------------------------- state
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time()
        self.today = day_key()
        self.today_dc_wh = 0.0
        self.today_active_sec = 0.0
        self.session_dc_wh = 0.0
        self.lifetime_dc_wh = 0.0
        self.peak_dc_w = 0.0
        self.days = {}
        self.hours = {}
        self.tracking_since = datetime.now().isoformat(timespec="seconds")
        self.history = deque(maxlen=HISTORY_MAX)
        self.load = {"cpu": 0.0, "gpu": 0.0, "disk": 0.0, "perf": 0.0}
        self.smoothed = {"cpu": 0.0, "gpu": 0.0, "disk": 0.0}
        self.rapl_mw = 0.0
        self.rapl_ts = 0.0
        self.rapl_available = False
        self.cpu_source = "model"
        self.watts = estimate_dc(self.smoothed)
        self.source = "starting"
        self.ps_latest = 0.0
        self.collector_proc = None

    def stop_collector(self):
        proc = self.collector_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # ----- persistence
    def load_data(self):
        try:
            raw = json.loads(DATA_FILE.read_text(encoding="utf8"))
        except Exception:
            return
        with self.lock:
            version = int(as_float(raw.get("version"), 1))
            self.tracking_since = raw.get("trackingSince") or self.tracking_since
            self.lifetime_dc_wh = as_float(raw.get("lifetimeDcWh"))
            self.days = _normalize_records(raw.get("days"))
            self.hours = _normalize_records(raw.get("hours"))

            saved_today = raw.get("today")
            saved_wh = as_float(raw.get("todayDcWh"))
            saved_active = as_float(raw.get("todayActiveSec"))
            saved_peak = as_float(raw.get("peakDcW"))
            today = day_key()

            if version >= DATA_VERSION and saved_today == today:
                record = _reconcile_record(saved_wh, saved_active, saved_peak)
                self.today = today
                self.today_dc_wh = record["wh"]
                self.today_active_sec = record["active"]
                self.peak_dc_w = record["peak"]
                self.days.pop(today, None)
            elif saved_today and saved_wh > 0 and saved_today != today:
                # A record from a previous day, in either schema.
                self.days[saved_today] = _reconcile_record(
                    saved_wh, saved_active, saved_peak
                )
            # A v1 "today" record is dropped on purpose: that schema had no
            # usable active seconds, so carrying it in would make the average
            # draw higher than the peak. Energy history from earlier days is
            # kept above.

            if not saved_today and today in self.days:
                record = self.days.pop(today)
                self.today_dc_wh = record["wh"]
                self.today_active_sec = record["active"]
                self.peak_dc_w = record["peak"]

            self.today = today

            if version < DATA_VERSION:
                # Old builds did not keep a trustworthy tracking start date.
                if self.days:
                    self.tracking_since = min(self.days) + "T00:00:00"
                else:
                    self.tracking_since = datetime.now().isoformat(timespec="seconds")

            if self.lifetime_dc_wh <= 0:
                self.lifetime_dc_wh = (
                    sum(record["wh"] for record in self.days.values())
                    + self.today_dc_wh
                )
            self._prune_locked()

    def save_data(self):
        with self.lock:
            payload = {
                "version": DATA_VERSION,
                "today": self.today,
                "todayDcWh": round1(self.today_dc_wh),
                "todayActiveSec": round1(self.today_active_sec),
                "peakDcW": round1(self.peak_dc_w),
                "lifetimeDcWh": round1(self.lifetime_dc_wh),
                "trackingSince": self.tracking_since,
                "days": {k: v for k, v in self.days.items() if k != self.today},
                "hours": dict(self.hours),
            }
        try:
            temp = DATA_FILE.with_suffix(".tmp")
            temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            temp.replace(DATA_FILE)
        except Exception as exc:
            print(f"[watt] could not save data.json: {exc}")

    def _prune_locked(self):
        cutoff_day = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d")
        for key in list(self.days):
            if key < cutoff_day:
                del self.days[key]
        cutoff_hour = (datetime.now() - timedelta(hours=72)).strftime("%Y-%m-%dT%H")
        for key in list(self.hours):
            if key < cutoff_hour:
                del self.hours[key]

    def roll_day(self):
        today = day_key()
        if today == self.today:
            return
        with self.lock:
            if self.today_dc_wh > 0 or self.today_active_sec > 0:
                self.days[self.today] = {
                    "wh": round1(self.today_dc_wh),
                    "active": round1(self.today_active_sec),
                    "peak": round1(self.peak_dc_w),
                }
            self.today = today
            self.today_dc_wh = 0.0
            self.today_active_sec = 0.0
            self.peak_dc_w = 0.0
            self._prune_locked()
        self.save_data()

    # ----- period helpers (call with lock held)
    def _record_for(self, key):
        if key == self.today:
            return {
                "wh": self.today_dc_wh,
                "active": self.today_active_sec,
                "peak": self.peak_dc_w,
            }
        return self.days.get(key) or {"wh": 0.0, "active": 0.0, "peak": 0.0}

    def _period(self, start, end):
        wh = active = 0.0
        peak = 0.0
        cursor = start
        while cursor <= end:
            record = self._record_for(cursor.strftime("%Y-%m-%d"))
            wh += record["wh"]
            active += record["active"]
            peak = max(peak, record["peak"])
            cursor += timedelta(days=1)
        tracked = active / 3600.0
        return {
            "dcWh": round2(wh),
            "trackedHours": round2(tracked),
            "activeSec": round1(active),
            "avgDcW": round1(wh / tracked) if active >= 1.0 else 0.0,
            "peakDcW": round1(peak),
        }

    def _series_today(self, now):
        out = []
        for h in range(24):
            key = f"{self.today}T{h:02d}"
            record = self.hours.get(key) or {"wh": 0.0, "active": 0.0, "peak": 0.0}
            out.append({
                "label": f"{h:02d}",
                "date": key,
                "dcWh": round1(record["wh"]),
                "active": round1(record["active"]),
                "current": h == now.hour,
            })
        return out

    def _series_week(self, today):
        out = []
        for i in range(6, -1, -1):
            day = today - timedelta(days=i)
            key = day.strftime("%Y-%m-%d")
            record = self._record_for(key)
            out.append({
                "label": day.strftime("%a"),
                "date": key,
                "dcWh": round1(record["wh"]),
                "active": round1(record["active"]),
                "current": key == self.today,
            })
        return out

    def _series_month(self, today):
        out = []
        for day_num in range(1, today.day + 1):
            day = today.replace(day=day_num)
            key = day.strftime("%Y-%m-%d")
            record = self._record_for(key)
            out.append({
                "label": str(day_num),
                "date": key,
                "dcWh": round1(record["wh"]),
                "active": round1(record["active"]),
                "current": day_num == today.day,
            })
        return out

    def _series_year(self, today):
        out = []
        for month in range(1, 13):
            wh = active = 0.0
            peak = 0.0
            cursor = date(today.year, month, 1)
            while cursor.month == month and cursor <= today:
                record = self._record_for(cursor.strftime("%Y-%m-%d"))
                wh += record["wh"]
                active += record["active"]
                peak = max(peak, record["peak"])
                cursor += timedelta(days=1)
            out.append({
                "label": MONTHS[month - 1],
                "date": f"{today.year}-{month:02d}",
                "dcWh": round1(wh),
                "active": round1(active),
                "current": month == today.month,
            })
        return out

    # ----- snapshot for the API
    def snapshot(self):
        now = datetime.now()
        today = now.date()
        week_start = today - timedelta(days=6)
        month_start = today.replace(day=1)
        year_start = today.replace(month=1, day=1)

        with self.lock:
            memory = memory_info()
            periods = {
                "today": self._period(today, today),
                "week": self._period(week_start, today),
                "month": self._period(month_start, today),
                "year": self._period(year_start, today),
            }
            series = {
                "today": self._series_today(now),
                "week": self._series_week(today),
                "month": self._series_month(today),
                "year": self._series_year(today),
            }
            days = [
                {"date": key, "dcWh": round1(value["wh"])}
                for key, value in sorted(self.days.items())[-14:]
            ]
            discrete = [g for g in MODEL["gpus"] if g.get("type") == "discrete"]
            os_up = pc_uptime_sec()
            boot_dt = now - timedelta(seconds=os_up) if os_up > 0 else now
            today_mid = now.replace(hour=0, minute=0, second=0, microsecond=0)
            start_today = max(today_mid, boot_dt)
            pc_on_today = max(0.0, (now - start_today).total_seconds())
            untracked_today = max(0.0, pc_on_today - self.today_active_sec)
            baseline_dc = estimate_dc({"cpu": 12.0, "gpu": 4.0, "disk": 2.0})["total"]
            return {
                "now": int(time.time() * 1000),
                "uptimeSec": int(time.time() - self.started),
                "pcUptimeSec": int(os_up),
                "bootTime": boot_dt.isoformat(timespec="seconds"),
                "pcOnTodaySec": int(pc_on_today),
                "untrackedTodaySec": int(untracked_today),
                "backfillEstimateDcW": round1(baseline_dc),
                "autostart": get_autostart(),
                "source": self.source,
                "system": SYSTEM,
                "sensor": {
                    "cpu": self.cpu_source,
                    "rapl": self.rapl_available,
                    "gpu": "model" if discrete else "package",
                },
                "watts": dict(self.watts),
                "load": {
                    "cpu": round1(self.smoothed["cpu"]),
                    "gpu": round1(self.smoothed["gpu"]),
                    "disk": round1(self.smoothed["disk"]),
                    "perf": round1(self.load["perf"]),
                },
                "mem": memory,
                "energy": {
                    "todayDcWh": round1(self.today_dc_wh),
                    "sessionDcWh": round1(self.session_dc_wh),
                    "lifetimeDcWh": round1(self.lifetime_dc_wh),
                    "peakDcW": round1(self.peak_dc_w),
                    "todayActiveSec": round1(self.today_active_sec),
                    "trackingSince": self.tracking_since,
                    "periods": periods,
                    "series": series,
                    "days": days,
                },
                "history": list(self.history),
                "model": MODEL,
            }


    def backfill_since_boot(self):
        """Estimate and record untracked energy between today's boot time and now."""
        os_up = pc_uptime_sec()
        if os_up <= 0:
            return {"addedSec": 0, "addedWh": 0.0}
        now_dt = datetime.now()
        boot_dt = now_dt - timedelta(seconds=os_up)
        today_mid = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt = max(today_mid, boot_dt)
        if start_dt >= now_dt:
            return {"addedSec": 0, "addedWh": 0.0}

        est_dc = estimate_dc({"cpu": 12.0, "gpu": 4.0, "disk": 2.0})["total"]
        total_added_sec = 0.0
        total_added_wh = 0.0

        with self.lock:
            cursor = start_dt.replace(minute=0, second=0, microsecond=0)
            end_hour = now_dt.replace(minute=0, second=0, microsecond=0)
            while cursor <= end_hour:
                h_start = max(start_dt, cursor)
                h_end = min(now_dt, cursor + timedelta(hours=1))
                overlap = max(0.0, (h_end - h_start).total_seconds())
                key = cursor.strftime("%Y-%m-%dT%H")
                rec = self.hours.setdefault(key, {"wh": 0.0, "active": 0.0, "peak": 0.0})
                add_sec = max(0.0, min(3600.0 - rec["active"], overlap - rec["active"]))
                if add_sec > 0.5:
                    add_wh = est_dc * add_sec / 3600.0
                    rec["wh"] += add_wh
                    rec["active"] += add_sec
                    rec["peak"] = max(rec["peak"], est_dc)
                    total_added_sec += add_sec
                    total_added_wh += add_wh
                cursor += timedelta(hours=1)

            if total_added_sec > 0:
                self.today_dc_wh += total_added_wh
                self.today_active_sec += total_added_sec
                self.lifetime_dc_wh += total_added_wh
                self.peak_dc_w = max(self.peak_dc_w, est_dc)
                if start_dt.isoformat(timespec="seconds") < self.tracking_since:
                    self.tracking_since = start_dt.isoformat(timespec="seconds")
        if total_added_sec > 0:
            self.save_data()
        return {"addedSec": round1(total_added_sec), "addedWh": round2(total_added_wh)}


STATE = State()


# ---------------------------------------------------------------- sensor feed
def collector_loop(state):
    script = BASE / "collector.ps1"
    if not script.exists():
        print("[watt] collector.ps1 missing - falling back to CPU-only sampling")
        return

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    while True:
        try:
            process = subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
            state.collector_proc = process
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    sample = json.loads(line)
                    cpu = float(sample.get("cpu") or 0)
                    gpu = float(sample.get("gpu") or 0)
                    disk = float(sample.get("disk") or 0)
                    perf = float(sample.get("perf") or 0)
                    rapl = float(sample.get("rapl") or 0)
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                now = time.time()
                with state.lock:
                    state.load["cpu"] = max(0.0, min(100.0, cpu))
                    state.load["gpu"] = max(0.0, min(100.0, gpu))
                    state.load["disk"] = max(0.0, min(100.0, disk))
                    state.load["perf"] = perf
                    state.rapl_mw = max(0.0, rapl)
                    state.rapl_ts = now
                    state.ps_latest = now
            process.wait()
        except FileNotFoundError:
            print("[watt] PowerShell not found - using CPU-only sampling")
            return
        except Exception as exc:
            print(f"[watt] collector error: {exc}")
        print("[watt] collector stopped, restarting in 3s")
        time.sleep(3)


def tick_loop(state):
    previous_times = system_times()
    last = time.time()

    while True:
        time.sleep(1.0)
        now = time.time()
        dt = min(5.0, max(0.0, now - last))
        last = now

        fresh = now - state.ps_latest < 6.0
        rapl_w = None
        if fresh and (now - state.rapl_ts) < 6.0 and 0.1 <= state.rapl_mw <= 2_000_000:
            rapl_w = state.rapl_mw / 1000.0

        if fresh:
            with state.lock:
                state.source = "sensors"
        else:
            idle, total = system_times()
            d_idle = idle - previous_times[0]
            d_total = total - previous_times[1]
            previous_times = (idle, total)
            busy = 0.0 if d_total <= 0 else 100.0 * (1.0 - d_idle / d_total)
            with state.lock:
                state.source = "fallback"
                state.load["cpu"] = max(0.0, min(100.0, busy))
                state.load["gpu"] = 0.0
                state.load["disk"] = 0.0

        with state.lock:
            for key in ("cpu", "gpu", "disk"):
                state.smoothed[key] += (state.load[key] - state.smoothed[key]) * 0.35
            watts = estimate_dc(state.smoothed, rapl_w)
            state.watts = watts
            state.cpu_source = watts.get("cpuSource", "model")
            state.rapl_available = rapl_w is not None

            dc = watts["total"]
            state.today_dc_wh += dc * dt / 3600.0
            state.today_active_sec += dt
            state.session_dc_wh += dc * dt / 3600.0
            state.lifetime_dc_wh += dc * dt / 3600.0
            state.peak_dc_w = max(state.peak_dc_w, dc)
            state.history.append([int(now * 1000), round1(dc)])

            key = hour_key(datetime.fromtimestamp(now))
            record = state.hours.setdefault(key, {"wh": 0.0, "active": 0.0, "peak": 0.0})
            record["wh"] += dc * dt / 3600.0
            record["active"] += dt
            record["peak"] = max(record["peak"], dc)

        state.roll_day()


# ---------------------------------------------------------------- HTTP
MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "WattDesk/2.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, content_type, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain; charset=utf-8")

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            data = {}

        if path == "/api/backfill":
            res = STATE.backfill_since_boot()
            self._send(200, json.dumps(res), "application/json; charset=utf-8")
            return

        if path == "/api/autostart":
            enabled = bool(data.get("enabled", True))
            try:
                state = set_autostart(enabled)
                self._send(200, json.dumps({"ok": True, "autostart": state}), "application/json; charset=utf-8")
            except Exception as exc:
                self._send(500, json.dumps({"ok": False, "error": str(exc)}), "application/json; charset=utf-8")
            return

        self._send(404, "Not found", "text/plain; charset=utf-8")

    def do_GET(self):
        path = unquote(urlparse(self.path).path)

        if path == "/api/stats":
            payload = json.dumps(STATE.snapshot(), ensure_ascii=False)
            self._send(200, payload, "application/json; charset=utf-8")
            return

        if path == "/api/health":
            self._send(
                200,
                json.dumps({"ok": True, "uptimeSec": int(time.time() - STATE.started)}),
                "application/json; charset=utf-8",
            )
            return

        if path == "/":
            path = "/index.html"

        target = (PUBLIC / path.lstrip("/")).resolve()
        try:
            target.relative_to(PUBLIC.resolve())
        except ValueError:
            self._send(403, "Forbidden", "text/plain; charset=utf-8")
            return

        if not target.is_file():
            self._send(404, "Not found", "text/plain; charset=utf-8")
            return

        try:
            body = target.read_bytes()
        except OSError:
            self._send(500, "Could not read file", "text/plain; charset=utf-8")
            return

        self._send(200, body, MIME.get(target.suffix.lower(), "application/octet-stream"))


# ---------------------------------------------------------------- boot
def autosave_loop(state):
    while True:
        time.sleep(15)
        state.save_data()


def main():
    STATE.load_data()

    script = BASE / "collector.ps1"
    if not script.exists():
        print("[watt] WARNING: collector.ps1 not found next to server.py")

    try:
        if sys.stdout is None:
            log_file = open(BASE / "wattdesk.log", "a", encoding="utf-8", errors="replace")
            sys.stdout = log_file
            sys.stderr = log_file
        else:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    print("Watt Desk starting...")
    threading.Thread(target=collector_loop, args=(STATE,), daemon=True).start()
    threading.Thread(target=tick_loop, args=(STATE,), daemon=True).start()
    threading.Thread(target=autosave_loop, args=(STATE,), daemon=True).start()

    try:
        httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10048:
            print(f"\nPort {PORT} is already in use. Is Watt Desk already running?")
            print("Close that window (or stop python.exe) and try again.\n")
        else:
            print(f"Could not start the server: {exc}")
        input("Press Enter to close...")
        return 1

    url = f"http://localhost:{PORT}"
    print(f"\n  Watt Desk is live at {url}")
    gpu_summary = ", ".join(g["name"] for g in SYSTEM["gpus"]) or "unknown graphics"
    print(f"  {SYSTEM['cpuShort']} | {SYSTEM['memGB']} GB {SYSTEM['memType']} | {gpu_summary}")
    print(f"  Max modelled draw: {SYSTEM['maxDcW']} W DC / {SYSTEM['maxWallW']} W at the wall")
    print("  Live data updates every second. Press Ctrl+C to stop.\n")

    if "--open" in sys.argv:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()

    atexit.register(STATE.save_data)
    atexit.register(STATE.stop_collector)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nSaving energy totals...")
    finally:
        STATE.stop_collector()
        STATE.save_data()
        httpd.server_close()
        print("Watt Desk stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
