# Watt Desk

A live electricity meter for a Windows PC, priced with **DESCO LT-A residential**
slabs in Dhaka. It shows what the machine is drawing now, what that costs per hour,
and how much energy it has used today, this week, this month and this year.

## Start it

Double-click **`start.bat`**.

That's it. It starts the Python server and opens <http://localhost:7777> in your
browser. Keep the console window open; press `Ctrl+C` in it to stop.

- Python 3 is required.
- No pip packages and no internet connection.
- The browser can be closed and reopened — energy keeps counting in the background.
- The dashboard also works on a phone on the same Wi-Fi, but the server only binds
  to this PC. See [Using it from a phone](#using-it-from-a-phone).

## What it shows

| Card | Meaning |
| --- | --- |
| Current draw | Wall watts right now, updated every second |
| Cost right now | Taka per hour at the current draw and marginal slab rate |
| Tracked today | kWh and taka accumulated since midnight while Watt Desk runs |
| Power chart | Last 5 minutes of wall watts |
| Energy over time | Today / Week / Month / Year totals, cost, average, peak and a bar chart |
| Where the watts go | CPU package, graphics, RAM, drives, board/fans, PSU loss, optional monitor |
| This device | Detected CPU, GPU, RAM, storage, motherboard, OS and sensor source |
| DESCO bill | Today's cost, projected monthly bill, and the slab ladder with your tier |

The **gauge scale is automatic**: it grows to cover the detected hardware's maximum
draw, with a 300 W floor, so a gaming PC does not peg the needle.

### Energy history

Watt Desk stores energy in hourly and daily buckets with the number of seconds it was
actually tracking. That makes the period totals honest even when the app is closed or
the PC sleeps.

- **Today** — since midnight, while Watt Desk was running.
- **Week** — the last 7 days, including today.
- **Month** — the calendar month to date.
- **Year** — the calendar year to date.

History starts on the first day you run this version and grows from there. Restarting
the server does **not** reset it: everything is in `data.json`. The bar chart shows PC
energy only; if a monitor is enabled, its energy is added to the kWh and cost totals
but not to the bars.

## How the watts are measured

Watt Desk uses two layers, in this order:

1. **CPU package power from RAPL** when Windows exposes the `Energy Meter` counter
   (common on modern Intel and AMD desktops). This is a real processor sensor, not a
   model. It includes the integrated GPU and the CPU's uncore/SoC, so those are not
   added twice.
2. **A hardware-aware model** when RAPL is unavailable. CPU package power is estimated
   from live `% Processor Utility`, the processor's TDP and core count, plus integrated
   graphics activity.

The rest of the machine is modelled from what was detected:

- **Discrete GPU** — TDP and 3D-engine load, with an idle floor.
- **RAM** — capacity and type (DDR4/DDR5/LPDDR).
- **Drives** — type and count (NVMe, SATA SSD, HDD), idle plus activity.
- **Board, fans, USB, NIC** — a desktop/laptop allowance.
- **PSU loss** — wall watts = internal DC ÷ efficiency.
- **Monitor** — optional and off by default.

The CPU, GPU and disk loads come from locale-independent CIM performance counters in
`collector.ps1`; RAPL uses the Windows Energy Meter counter. If PowerShell or a counter
set is missing, that part falls back gracefully instead of breaking the page.

### How accurate is it?

With RAPL available, the largest component — the CPU package — is **measured**. RAM,
drives, board and PSU loss are estimates, so expect roughly **±10–15%** against a
plug-in wall meter, and less on a desktop whose parts are well known. Without RAPL,
the CPU is also a model, so treat the number as a good estimate rather than a meter
reading.

A reading in the 50–70 W range at idle/light browsing is normal for a recent desktop
with an SSD, a hard drive and a 65 W-class CPU. The exact figure moves with background
tasks, browser tabs, drive spin-ups and the PSU's efficiency at low load.

The model is intentionally portable: it never assumes this particular Ryzen 5 5600G,
this MSI board or this disk set. It reads the hardware at startup and adjusts.

## Settings

The gear icon opens the assumptions drawer:

- **PSU efficiency** — 80 Plus White/Bronze/Gold/Platinum/Titanium, or an older
  unrated PSU.
- **Monitor** — off by default; enable it and enter the monitor's watts.
- **Hours on per day** — separate **hours and minutes** fields, used only for the
  monthly projection. The live meter always uses real data.
- **5% VAT** and **৳40 meter rent** — both toggleable.

The monthly projection multiplies the current wall draw by the hours/minutes you enter
and 30 days, then applies the DESCO slab ladder, VAT and optional meter rent. It is a
projection from *right now*, not a promise: the real bill follows actual use.

## DESCO tariff used

LT-A residential, retail tariff effective **June 2026** (desco.gov.bd):

| Slab | Units | ৳/kWh |
| --- | --- | --- |
| Lifeline | 0–50 (whole bill if ≤ 50) | 4.63 |
| First step | 0–75 | 5.26 |
| Second step | 76–200 | 8.50 |
| Third step | 201–300 | 9.10 |
| Fourth step | 301–400 | 9.62 |
| Fifth step | 401–600 | 15.01 |
| Sixth step | 601+ | 17.35 |

The bill adds 5% VAT and, for the monthly projection, ৳40 meter rent (both toggleable).
Demand charge is not applied to LT-A slab consumers. Period costs in the dashboard use
the **marginal slab rate** so they agree with the live cost-per-hour figure; the slab
ladder shows the full bill structure.

## Files

```
pc-power-monitor/
├─ start.bat          one-click launcher
├─ server.py          Python server: API, hardware detection, model, history
├─ collector.ps1      live Windows performance counters + RAPL stream
├─ hardware.ps1       one-shot hardware inventory (no serial numbers)
├─ public/index.html  the dashboard (single file, no build step)
└─ data.json          hourly/daily energy history and settings baseline
```

The dashboard reads `GET /api/stats` once per second. The server binds to
`127.0.0.1:7777` only, so it is not exposed to the network.

## Using it from a phone

The page is responsive and works on a phone, but by default the server is bound to
`127.0.0.1` for safety. To open it from another device on the same Wi-Fi, run the
server with a LAN bind and use the PC's local IP:

```bat
set HOST=0.0.0.0
python server.py
```

Then browse to `http://<pc-ip>:7777` from the phone. Only do this on a trusted network;
the dashboard has no login.

## Troubleshooting

- **"Port 7777 is already in use"** — Watt Desk is probably already running. Use that
  window, or close `python.exe` and start again.
- **Status shows "live estimate" instead of "live sensor"** — RAPL is not exposed on
  this machine, so the CPU is modelled from live load. Everything else still works.
- **Status shows "CPU fallback"** — PowerShell counters failed. CPU usage is still live,
  but GPU/disk load is treated as zero, so totals read a little low.
- **Numbers look stale** — refresh the page; the server keeps counting regardless.
- **Reset the history** — stop the server, delete or rename `data.json`, start again.
  A new file is created on the next sample.
- **Python not found** — install Python 3 from <https://www.python.org/downloads/> and
  tick "Add python.exe to PATH".

## Privacy

Everything stays on this PC. Hardware detection reads model names, capacities and
counts from Windows — no serial numbers, no usernames, no telemetry. The server makes
no outbound requests.
