(() => {
  'use strict';

  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const LIVE_API = '/api/stats';
  const ALT_API = 'http://127.0.0.1:7777/api/stats';
  const WINDOW_MS = 5 * 60 * 1000;
  const STORE_KEY = 'wattdesk.cfg.v2';

  const DEFAULTS = {
    eff: 0.85,
    monitorOn: false,
    monitorW: 24,
    hours: 8,
    minutes: 0,
    baseKwh: 0,
    vat: true,
    rent: true,
  };

  const savedCfg = readCfg();
  const cfg = Object.assign({}, DEFAULTS, savedCfg);
  cfg.eff = clamp(Number(cfg.eff) || 0.85, 0.5, 1);
  cfg.monitorW = clamp(Number(cfg.monitorW) || 0, 0, 500);
  cfg.hours = clamp(Math.round(Number(cfg.hours) || 0), 0, 24);
  cfg.minutes = clamp(Math.round(Number(cfg.minutes) || 0), 0, 59);
  if (cfg.hours >= 24) { cfg.hours = 24; cfg.minutes = 0; }
  cfg.baseKwh = clamp(Number(cfg.baseKwh) || 0, 0, 5000);
  let cfgTouched = Object.keys(savedCfg).length > 0;

  const DEFAULT_MODEL = {
    cpuTdpW: 65, cpuIdleW: 9.8, cpuGainW: 78, igpuGainW: 13, cpuCapW: 87.8,
    ramW: 5.8, storageIdleW: 4.6, storageActiveW: 8.5, boardW: 10,
    defaultPsuEff: 0.85, gpuTdpW: 0, gpuIdleW: 0, gpus: [],
  };

  /* DESCO LT-A residential slabs, retail tariff effective June 2026. */
  const SLABS = [
    { min: 0, max: 50, rate: 4.63, name: 'Lifeline' },
    { min: 0, max: 75, rate: 5.26, name: 'First step' },
    { min: 75, max: 200, rate: 8.50, name: 'Second step' },
    { min: 200, max: 300, rate: 9.10, name: 'Third step' },
    { min: 300, max: 400, rate: 9.62, name: 'Fourth step' },
    { min: 400, max: 600, rate: 15.01, name: 'Fifth step' },
    { min: 600, max: Infinity, rate: 17.35, name: 'Sixth step' },
  ];

  const COLORS = {
    cpu: '#c6ff4a', gpu: '#60a5fa', ram: '#5eead4', storage: '#a78bfa',
    board: '#94a3b8', psu: '#ffb545', monitor: '#fb7185',
  };

  let snapshot = null;
  let endpoint = LIVE_API;
  let mode = 'connecting';
  let failures = 0;
  let demoState = null;
  let lastRender = 0;
  let chartWindowMs = 60000;
  let chartAnchor = Date.now();
  let usagePeriod = 'today';

  /* ---------------- config ---------------- */
  function readCfg() {
    try { return JSON.parse(localStorage.getItem(STORE_KEY) || '{}'); } catch (_) { return {}; }
  }
  function saveCfg() {
    try { localStorage.setItem(STORE_KEY, JSON.stringify(cfg)); } catch (_) {}
  }

  /* ---------------- format ---------------- */
  const moneyFmt = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2, minimumFractionDigits: 2 });
  const money0Fmt = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });

  function money(n) {
    if (!Number.isFinite(n)) n = 0;
    if (n >= 10000) return '৳' + money0Fmt.format(n);
    return '৳' + moneyFmt.format(n);
  }
  function kwh(n) {
    if (!Number.isFinite(n)) n = 0;
    if (n < 1) return n.toFixed(3);
    return n < 10 ? n.toFixed(2) : n.toFixed(1);
  }
  function watts(n) {
    if (!Number.isFinite(n)) n = 0;
    return n >= 100 ? Math.round(n).toString() : n.toFixed(1);
  }
  function clamp(n, a, b) { return Math.max(a, Math.min(b, n)); }
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }
  function formatDuration(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    if (sec < 60) return `${sec}s`;
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
    return `${m}m`;
  }
  function formatClock(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '—';
    return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  }
  function formatTime(hours, minutes) {
    const h = clamp(Math.round(Number(hours) || 0), 0, 24);
    const m = clamp(Math.round(Number(minutes) || 0), 0, 59);
    if (h >= 24) return '24 h';
    if (h === 0 && m === 0) return '0 h';
    if (m === 0) return `${h} h`;
    return `${h} h ${m} min`;
  }
  function formatDate(iso) {
    if (!iso) return 'today';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return 'today';
    return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
  }
  function dailyHours() {
    return clamp((Number(cfg.hours) || 0) + (Number(cfg.minutes) || 0) / 60, 0, 24);
  }
  function shortGpu(name) {
    let text = String(name || 'GPU');
    text = text.replace(/\(TM\)|\(R\)|\(C\)/gi, '');
    text = text.replace(/AMD Radeon\s*/i, 'Radeon ');
    text = text.replace(/NVIDIA GeForce\s*/i, 'GeForce ');
    text = text.replace(/Intel\(R\)\s*/i, 'Intel ');
    return text.replace(/\s+/g, ' ').trim();
  }
  function gpuSummary(sys) {
    const gpus = (sys && sys.gpus) || [];
    if (!gpus.length) return 'integrated graphics';
    const first = gpus[0];
    const extra = gpus.length > 1 ? ` +${gpus.length - 1}` : '';
    if (first.type === 'integrated') return `${shortGpu(first.name)} · iGPU${extra}`;
    const tdp = first.tdpW ? ` · ${first.tdpW} W` : '';
    return `${shortGpu(first.name)}${tdp}${extra}`;
  }

  /* ---------------- DESCO LT-A tariff ---------------- */
  function energyCharge(units) {
    if (units <= 0) return 0;
    if (units <= 50) return units * 4.63;
    let c = Math.min(units, 75) * 5.26;
    if (units > 75) c += (Math.min(units, 200) - 75) * 8.50;
    if (units > 200) c += (Math.min(units, 300) - 200) * 9.10;
    if (units > 300) c += (Math.min(units, 400) - 300) * 9.62;
    if (units > 400) c += (Math.min(units, 600) - 400) * 15.01;
    if (units > 600) c += (units - 600) * 17.35;
    return c;
  }
  function withVat(amount) { return cfg.vat ? amount * 1.05 : amount; }
  function energyCost(units) { return withVat(energyCharge(units)); }
  function incrementalEnergyCost(pcUnits, baseUnits) {
    return Math.max(0, energyCost(baseUnits + pcUnits) - energyCost(baseUnits));
  }
  function monthlyBill(pcUnits, baseUnits) {
    if (baseUnits > 0) {
      return incrementalEnergyCost(pcUnits, baseUnits);
    }
    return energyCost(pcUnits) + (cfg.rent ? 40 : 0);
  }
  function marginalRate(totalUnits) {
    if (totalUnits <= 50) return 4.63;
    if (totalUnits <= 75) return 5.26;
    if (totalUnits <= 200) return 8.50;
    if (totalUnits <= 300) return 9.10;
    if (totalUnits <= 400) return 9.62;
    if (totalUnits <= 600) return 15.01;
    return 17.35;
  }
  function tierIndex(totalUnits) {
    if (totalUnits <= 50) return 0;
    if (totalUnits <= 75) return 1;
    if (totalUnits <= 200) return 2;
    if (totalUnits <= 300) return 3;
    if (totalUnits <= 400) return 4;
    if (totalUnits <= 600) return 5;
    return 6;
  }

  /* ---------------- power model ---------------- */
  function estimateDc(load, model) {
    const m = model || DEFAULT_MODEL;
    const cu = clamp(load.cpu / 100, 0, 1);
    const gu = clamp(load.gpu / 100, 0, 1);
    const du = clamp(load.disk / 100, 0, 1);
    const cpu = Math.min(
      m.cpuCapW,
      m.cpuIdleW + m.cpuGainW * Math.pow(cu, 1.15) + (m.igpuGainW || 0) * Math.pow(gu, 1.4)
    );
    let gpu = 0;
    const discrete = (m.gpus || []).filter(g => g.type === 'discrete');
    if (discrete.length) {
      const share = 1 / discrete.length;
      for (const card of discrete) {
        const tdp = Number(card.tdpW) || 0;
        const idle = Number(card.idleW) || 0;
        gpu += Math.min(tdp * 1.05, idle + Math.max(0, tdp - idle) * Math.pow(clamp(gu * share, 0, 1), 1.15));
      }
    }
    const storage = m.storageIdleW + m.storageActiveW * du;
    return {
      cpu, gpu, ram: m.ramW, storage, board: m.boardW,
      total: cpu + gpu + m.ramW + storage + m.boardW,
      cpuSource: 'model',
    };
  }

  /* ---------------- live data ---------------- */
  function apiBase() {
    if (endpoint.startsWith('http')) return endpoint.replace(/\/api\/stats$/, '');
    return '';
  }

  async function fetchStats() {
    const candidates = endpoint === LIVE_API ? [LIVE_API, ALT_API] : [endpoint, LIVE_API, ALT_API];
    for (const url of candidates) {
      try {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), 2500);
        const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
        clearTimeout(timer);
        if (!res.ok) continue;
        const data = await res.json();
        if (data && data.watts && Array.isArray(data.history)) {
          endpoint = url;
          return data;
        }
      } catch (_) {}
    }
    throw new Error('offline');
  }

  function adoptLive(data) {
    snapshot = data;
    mode = data.source === 'fallback' ? 'fallback' : 'live';
    failures = 0;
    if (!cfgTouched && data.system && Number(data.system.defaultPsuEff)) {
      cfg.eff = clamp(Number(data.system.defaultPsuEff) || 0.85, 0.5, 1);
      cfgTouched = true;
      saveCfg();
      syncControls();
    }
    if (typeof data.autostart === 'boolean') {
      $('#autostartInput').checked = data.autostart;
    }
  }

  /* ---------------- demo ---------------- */
  function startDemo() {
    if (mode === 'demo') return;
    mode = 'demo';
    demoState = {
      phase: 0, dcWh: 0, startedAt: Date.now(), peak: 0, history: [],
      cpu: 20, gpu: 6, disk: 3, memPct: 61.5,
    };
  }

  function demoBars(count, current, totalWh, labels) {
    return Array.from({ length: count }, (_, i) => {
      const wave = 0.3 + 0.7 * Math.abs(Math.sin((i + 1) * 1.37));
      const wh = i === current ? totalWh : totalWh * wave / Math.max(7, count);
      return {
        label: labels[i], date: `demo-${i}`,
        dcWh: Math.max(0, Math.round(wh * 100) / 100),
        active: i === current ? 3600 : 0, current: i === current,
      };
    });
  }

  function demoSnapshot() {
    const d = demoState;
    d.phase += 0.07;
    const burst = Math.sin(d.phase * 0.31) > 0.82 ? 22 : 0;
    d.cpu = clamp(17 + 9 * Math.sin(d.phase) + (Math.random() * 8 - 4) + burst, 3, 86);
    d.gpu = clamp(6 + 3.5 * Math.sin(d.phase * 1.9) + (Math.random() * 3 - 1.5), 0, 38);
    d.disk = clamp(2 + Math.random() * 5, 0, 40);

    const w = estimateDc({ cpu: d.cpu, gpu: d.gpu, disk: d.disk }, DEFAULT_MODEL);
    const now = Date.now();
    d.dcWh += w.total / 3600;
    d.peak = Math.max(d.peak, w.total);
    d.history.push([now, w.total]);
    while (d.history.length > 300) d.history.shift();

    const activeSec = Math.max(1, (now - d.startedAt) / 1000);
    const tracked = activeSec / 3600;
    const mkPeriod = (mult) => ({
      dcWh: Math.round(d.dcWh * mult * 100) / 100,
      trackedHours: Math.round(tracked * mult * 100) / 100,
      activeSec: Math.round(activeSec * mult),
      avgDcW: Math.round(w.total * 10) / 10,
      peakDcW: Math.round(d.peak * 10) / 10,
    });

    const nowDate = new Date(now);
    const hour = nowDate.getHours();
    const dayNow = nowDate.getDate();
    const monthNow = nowDate.getMonth();
    const monthLabels = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    const todayLabels = Array.from({ length: 24 }, (_, h) => String(h).padStart(2, '0'));
    const weekLabels = Array.from({ length: 7 }, (_, i) => {
      const dd = new Date(now); dd.setDate(dd.getDate() - (6 - i));
      return dd.toLocaleDateString(undefined, { weekday: 'short' });
    });
    const monthDayLabels = Array.from({ length: dayNow }, (_, i) => String(i + 1));

    const sys = {
      host: 'DEMO',
      cpu: 'AMD Ryzen 5 5600G with Radeon Graphics',
      cpuShort: 'AMD Ryzen 5 5600G',
      cores: 6, threads: 12, baseGHz: 3.9, socket: 'AM4', tdpW: 65,
      gpu: 'AMD Radeon(TM) Graphics',
      gpus: [{ name: 'AMD Radeon(TM) Graphics', type: 'integrated', vramGB: null, tdpW: null, driver: 'demo' }],
      memGB: 32, memType: 'DDR4', memSpeed: 3200, memModules: 2,
      board: 'MSI B450-A PRO MAX', bios: 'demo',
      os: 'Windows 11 (demo)', platform: 'Windows 11', chassis: 'Desktop', laptop: false,
      disks: [{ name: 'NVMe SSD 512GB', sizeGB: 512, media: 'SSD', bus: 'NVMe' }],
      maxDcW: 122.8, maxWallW: 144.5, defaultPsuEff: 0.85,
    };

    return {
      now, uptimeSec: activeSec, pcUptimeSec: activeSec, bootTime: new Date(d.startedAt).toISOString(),
      pcOnTodaySec: activeSec, untrackedTodaySec: 0, backfillEstimateDcW: 35, autostart: false,
      source: 'demo', system: sys,
      sensor: { cpu: 'model', rapl: false, gpu: 'package' },
      watts: {
        cpu: Math.round(w.cpu * 10) / 10, gpu: Math.round(w.gpu * 10) / 10,
        ram: w.ram, storage: Math.round(w.storage * 10) / 10, board: w.board,
        total: Math.round(w.total * 10) / 10, cpuSource: 'model',
      },
      load: { cpu: d.cpu, gpu: d.gpu, disk: d.disk, perf: 105 },
      mem: { totalGB: 32, usedGB: 19.7, pct: d.memPct },
      energy: {
        todayDcWh: d.dcWh, sessionDcWh: d.dcWh, lifetimeDcWh: d.dcWh,
        peakDcW: d.peak, todayActiveSec: activeSec,
        trackingSince: new Date(d.startedAt).toISOString(),
        periods: { today: mkPeriod(1), week: mkPeriod(4.6), month: mkPeriod(18), year: mkPeriod(120) },
        series: {
          today: demoBars(24, hour, d.dcWh, todayLabels),
          week: demoBars(7, 6, d.dcWh * 4.6, weekLabels),
          month: demoBars(dayNow, dayNow - 1, d.dcWh * 18, monthDayLabels),
          year: demoBars(12, monthNow, d.dcWh * 120, monthLabels),
        },
        days: [],
      },
      history: d.history.slice(), model: DEFAULT_MODEL, isDemo: true,
    };
  }

  /* ---------------- render ---------------- */
  const gaugeCirc = 2 * Math.PI * 102;

  function render() {
    if (!snapshot) return;
    const s = snapshot;
    const sys = s.system || {};
    const model = s.model || DEFAULT_MODEL;
    const sensor = s.sensor || {};
    const sensorCpu = sensor.cpu || (s.watts && s.watts.cpuSource) || 'model';

    // Reconcile DC parts so component sum === totalWall
    const wCpu = Number(s.watts.cpu) || 0;
    const wGpu = Number(s.watts.gpu) || 0;
    const wRam = Number(s.watts.ram) || 0;
    const wStorage = Number(s.watts.storage) || 0;
    const wBoard = Number(s.watts.board) || 0;
    const dc = wCpu + wGpu + wRam + wStorage + wBoard;

    const wallPc = dc / cfg.eff;
    const loss = Math.max(0, wallPc - dc);
    const monitor = cfg.monitorOn ? Number(cfg.monitorW) || 0 : 0;
    const totalWall = wallPc + monitor;

    const maxDc = Number(sys.maxDcW)
      || (Number(model.cpuCapW) || 0) + (Number(model.ramW) || 0)
       + (Number(model.storageIdleW) || 0) + (Number(model.storageActiveW) || 0)
       + (Number(model.boardW) || 0) + (Number(model.gpuTdpW) || 0);
    const gaugeMax = Math.max(300, Math.ceil(((maxDc / cfg.eff) + monitor) / 100) * 100);

    const periods = (s.energy && s.energy.periods) || {};
    const todayP = periods.today || null;
    const todayActiveSec = todayP ? Number(todayP.activeSec || 0) : Number(s.energy.todayActiveSec || 0);
    const trackedHours = todayActiveSec / 3600;
    const todayDcWh = todayP ? Number(todayP.dcWh || 0) : Number(s.energy.todayDcWh || 0);
    const todayKwh = (todayDcWh / 1000 / cfg.eff) + (monitor * trackedHours / 1000);

    // Live monthly projection reacts in real time to current wall watts
    const projKwh = totalWall * dailyHours() * 30 / 1000;
    const projBill = monthlyBill(projKwh, cfg.baseKwh);

    // Keep recorded today/period marginal rate stable using today's average once >= 30s tracked
    const avgDcW = todayP ? Number(todayP.avgDcW || 0) : 0;
    const stableWall = (todayActiveSec >= 30 && avgDcW > 0) ? (avgDcW / cfg.eff + monitor) : totalWall;
    const stableProjKwh = stableWall * dailyHours() * 30 / 1000;
    const effRate = marginalRate(cfg.baseKwh + stableProjKwh) * (cfg.vat ? 1.05 : 1);
    const liveRate = marginalRate(cfg.baseKwh + projKwh) * (cfg.vat ? 1.05 : 1);
    const todayCost = todayKwh * effRate;

    /* topbar & banners */
    $('#machineSummary').innerHTML = `<strong>${esc(sys.cpuShort || sys.cpu || 'PC')}</strong> · ${sys.memGB || '?'} GB ${esc(sys.memType && sys.memType !== 'Unknown' ? sys.memType : 'RAM')} · ${esc(gpuSummary(sys))}`;
    const pcOnToday = Number(s.pcOnTodaySec || 0);
    $('#bootPill').textContent = pcOnToday > 0
      ? `PC on ${formatDuration(pcOnToday)} (boot ${formatClock(s.bootTime)})`
      : `Session ${formatDuration(s.uptimeSec)}`;

    const isDemo = mode === 'demo';
    const isFallback = mode === 'fallback';
    const isRapl = sensorCpu === 'rapl';
    $('#demoBanner').hidden = !isDemo;

    const untracked = Number(s.untrackedTodaySec || 0);
    const showBootBanner = !isDemo && untracked > 120;
    $('#bootBanner').hidden = !showBootBanner;
    if (showBootBanner) {
      const estDc = Number(s.backfillEstimateDcW || 35);
      const estWall = (estDc / cfg.eff) + monitor;
      const estKwh = (estWall * (untracked / 3600)) / 1000;
      $('#bootBannerText').innerHTML = `PC has been running since <strong>${esc(formatClock(s.bootTime))}</strong> (${formatDuration(pcOnToday)}), with <strong>${formatDuration(untracked)}</strong> untracked while Watt Desk was closed (+~${kwh(estKwh)} kWh at ${Math.round(estWall)} W).`;
      $('#autostartQuickBtn').hidden = !!s.autostart;
    }

    $('#modeTag').textContent = isDemo ? 'demo' : isRapl ? 'RAPL sensor' : 'live model';
    $('#statusChip').className = 'pill' + (isDemo ? ' demo' : isFallback ? ' warn' : '');
    $('#sourceLabel').textContent = isDemo ? 'Demo' : isFallback ? 'CPU fallback' : isRapl ? 'Live · RAPL' : 'Live · model';

    /* hero gauge */
    $('#watts').textContent = watts(totalWall);
    $('#dcBadge').textContent = `${watts(dc)} W DC`;
    const frac = clamp(totalWall / gaugeMax, 0, 1);
    $('#gaugeArc').style.strokeDashoffset = String(gaugeCirc * (1 - frac));
    $('#gaugeScale').textContent = `Scale 0–${gaugeMax} W · ${Math.round(cfg.eff * 100)}% PSU${monitor > 0 ? ` + ${monitor} W display` : ''}`;
    $('#todayKwh').textContent = `${kwh(todayKwh)} kWh`;
    $('#todayTracked').textContent = `${formatDuration(todayActiveSec)} tracked`;
    $('#todayCost').textContent = money(todayCost);
    $('#todayCostSub').textContent = cfg.baseKwh > 0 ? `marginal (+${cfg.baseKwh} kWh base)` : 'marginal';
    $('#costHour').textContent = money((totalWall / 1000) * liveRate);
    $('#costRate').textContent = `৳${liveRate.toFixed(2)}/kWh`;

    /* load strip */
    const cpuLoad = Number(s.load.cpu) || 0;
    const gpuLoad = Number(s.load.gpu) || 0;
    $('#cpuPct').textContent = Math.round(cpuLoad);
    $('#cpuBar').style.width = clamp(cpuLoad, 0, 100) + '%';
    $('#gpuPct').textContent = Math.round(gpuLoad);
    $('#gpuBar').style.width = clamp(gpuLoad, 0, 100) + '%';
    $('#ramPct').textContent = Math.round(Number(s.mem.pct) || 0);
    $('#ramBar').style.width = clamp(Number(s.mem.pct) || 0, 0, 100) + '%';
    $('#ramNote').textContent = `${Number(s.mem.usedGB).toFixed(1)} / ${s.mem.totalGB} GB${sys.memType && sys.memType !== 'Unknown' ? ' · ' + sys.memType : ''}`;
    const ghz = sys.baseGHz && s.load.perf ? sys.baseGHz * s.load.perf / 100 : 0;
    $('#cpuNote').textContent = ghz
      ? `${ghz.toFixed(2)} GHz · ${sys.cores || '?'}C/${sys.threads || '?'}T`
      : `${sys.cores || '?'}C/${sys.threads || '?'}T · ${model.cpuTdpW || '?'} W TDP`;
    const discrete = (sys.gpus || []).filter(g => g.type === 'discrete');
    $('#gpuLabel').textContent = discrete.length ? 'GPU' : 'iGPU';
    $('#gpuNote').textContent = gpuSummary(sys);

    /* 5-min chart */
    const hist = chartPoints(s);
    drawChart(hist);
    $('#chartNow').textContent = watts(totalWall) + ' W';
    const peakDc = todayP ? Number(todayP.peakDcW) || 0 : Number(s.energy.peakDcW) || 0;
    const peakWall = peakDc ? peakDc / cfg.eff + monitor : 0;
    $('#chartPeak').textContent = peakWall ? `peak ${Math.round(peakWall)} W today` : 'peak —';

    /* breakdown */
    const mediaCount = {};
    for (const disk of sys.disks || []) mediaCount[disk.media || 'Drive'] = (mediaCount[disk.media || 'Drive'] || 0) + 1;
    const diskTypes = Object.entries(mediaCount).map(([k, v]) => `${v}× ${k}`).join(' + ') || 'drives';
    const parts = [{
      key: 'cpu', name: 'CPU package',
      note: sensorCpu === 'rapl'
        ? ((sys.gpus || []).some(g => g.type === 'integrated') ? 'RAPL sensor · CPU + iGPU' : 'RAPL sensor · whole package')
        : `modelled from ${Math.round(cpuLoad)}% CPU load`,
      w: wCpu,
    }];
    if (wGpu > 0) {
      parts.push({
        key: 'gpu', name: 'Graphics',
        note: discrete.map(g => `${shortGpu(g.name)}${g.tdpW ? ' · ' + g.tdpW + ' W' : ''}`).join(' + '),
        w: wGpu,
      });
    }
    parts.push(
      { key: 'ram', name: 'Memory', note: `${sys.memGB} GB ${sys.memType && sys.memType !== 'Unknown' ? sys.memType : 'RAM'}${sys.memSpeed ? ' · ' + sys.memSpeed + ' MHz' : ''}`, w: wRam },
      { key: 'storage', name: 'Drives', note: `${(sys.disks || []).length} detected · ${diskTypes}`, w: wStorage },
      { key: 'board', name: 'Board, fans & USB', note: 'chipset · VRM · fans · NIC', w: wBoard },
      { key: 'psu', name: 'PSU conversion loss', note: `${Math.round(cfg.eff * 100)}% efficiency`, w: loss },
    );
    if (monitor > 0) parts.push({ key: 'monitor', name: 'Monitor', note: 'external display', w: monitor });

    const denom = totalWall || 1;
    $('#stack').innerHTML = parts.map(p =>
      `<i style="width:${clamp((p.w / denom) * 100, 0, 100)}%;background:${COLORS[p.key]}" title="${esc(p.name)}: ${p.w.toFixed(1)} W"></i>`
    ).join('');
    $('#breakdownRows').innerHTML = parts.map(p => `
      <div class="brow">
        <span class="sw" style="background:${COLORS[p.key]}"></span>
        <span class="nm">${p.name}<em>${esc(p.note)}</em></span>
        <span class="vv">${watts(p.w)} W<span>${Math.round((p.w / denom) * 100)}%</span></span>
      </div>`).join('');
    $('#breakdownSum').textContent = watts(totalWall);
    $('#breakdownTotal').textContent = watts(totalWall) + ' W';
    $('#breakdownSub').textContent = monitor > 0
      ? 'Wall draw by component (includes PSU loss + display)'
      : 'Wall draw by component (includes PSU loss)';

    /* bill */
    $('#billToday').textContent = money(todayCost);
    $('#billTodayKwh').textContent = `${kwh(todayKwh)} kWh · marginal`;
    $('#billMonth').textContent = money(projBill);
    $('#billMonthKwh').textContent = `${kwh(projKwh)} kWh / month`;
    $('#projHours').textContent = `${formatTime(cfg.hours, cfg.minutes)}/day`;
    $('#projWatts').textContent = Math.round(totalWall) + ' W';
    $('#tierTag').textContent = SLABS[tierIndex(cfg.baseKwh + projKwh)].name;
    renderSlabs(cfg.baseKwh + projKwh);

    const monthP = periods.month || null;
    const monthActiveH = monthP ? (Number(monthP.activeSec || 0) / 3600) : 0;
    const monthKwh = monthP ? (Number(monthP.dcWh || 0) / 1000 / cfg.eff + (monitor * monthActiveH) / 1000) : 0;
    const monthCost = incrementalEnergyCost(monthKwh, cfg.baseKwh);
    $('#mtd').innerHTML = `Recorded this month: <b>${kwh(monthKwh)} kWh</b> · <b>${money(monthCost)}</b>`;
    $('#rentNote').textContent = cfg.baseKwh > 0
      ? '(marginal over household baseline)'
      : (cfg.rent ? 'and ৳40 meter rent' : '(meter rent excluded)');

    /* sections */
    renderUsage(s, effRate, monitor);
    renderDevice(s, sensorCpu);
    updateModelNote(s, sensorCpu);
    updateSpecs(s);
    $('#footSensor').textContent = sensorCpu === 'rapl' ? 'RAPL energy counter' : 'live-load model';
  }

  function renderUsage(s, rate, monitor) {
    const periods = (s.energy && s.energy.periods) || {};
    const p = periods[usagePeriod] || { dcWh: 0, trackedHours: 0, activeSec: 0, avgDcW: 0, peakDcW: 0 };
    const activeSec = Number(p.activeSec || 0) || (Number(p.trackedHours || 0) * 3600);
    const tracked = activeSec / 3600;
    const pcKwh = (Number(p.dcWh) || 0) / 1000 / cfg.eff;
    const monKwh = (monitor * tracked) / 1000;
    const totalKwh = pcKwh + monKwh;
    const avgWall = activeSec >= 1 ? ((Number(p.avgDcW) || 0) / cfg.eff + monitor) : 0;
    const peakWall = (Number(p.peakDcW) || 0) > 0 ? ((Number(p.peakDcW) || 0) / cfg.eff + monitor) : 0;

    $('#usageKwh').textContent = `${kwh(totalKwh)} kWh`;
    $('#usageKwhSub').textContent = monitor > 0
      ? `PC ${kwh(pcKwh)} + monitor ${kwh(monKwh)}`
      : activeSec > 0 ? `${formatDuration(activeSec)} tracked` : 'no samples yet';
    $('#usageCost').textContent = money(totalKwh * rate);
    $('#usageCostSub').textContent = `at ৳${rate.toFixed(2)}/kWh marginal`;
    $('#usageAvg').textContent = `${watts(avgWall)} W`;
    $('#usageAvgSub').textContent = activeSec > 0 ? `across ${formatDuration(activeSec)}` : 'waiting for samples';
    $('#usagePeak').textContent = `${watts(peakWall)} W`;

    const series = (s.energy && s.energy.series && s.energy.series[usagePeriod]) || [];
    const maxWh = Math.max(0, ...series.map(x => Number(x.dcWh) || 0));
    if (!series.length || maxWh <= 0) {
      $('#usageBars').innerHTML = '<div class="usage-empty">No samples recorded in this period yet.</div>';
      $('#usageLabels').innerHTML = '';
    } else {
      $('#usageBars').innerHTML = series.map(x => {
        const wh = Number(x.dcWh) || 0;
        const barSec = Number(x.active || 0);
        const barKwh = (wh / 1000 / cfg.eff) + (monitor * (barSec / 3600) / 1000);
        const pct = wh > 0 ? Math.max(4, (wh / maxWh) * 100) : 2;
        const title = `${x.date || x.label} · ${kwh(barKwh)} kWh (${formatDuration(barSec)})`;
        return `<div class="usage-bar${x.current ? ' is-current' : ''}${wh <= 0 ? ' is-empty' : ''}" title="${esc(title)}"><i style="height:${pct.toFixed(1)}%"></i></div>`;
      }).join('');
      const step = series.length > 20 ? 3 : series.length > 12 ? 2 : 1;
      $('#usageLabels').innerHTML = series.map((x, i) =>
        `<span>${i % step === 0 || x.current ? esc(x.label) : ''}</span>`
      ).join('');
    }

    const since = formatDate(s.energy && s.energy.trackingSince);
    $('#usageNote').textContent = `History starts ${since}. Bars show PC energy${monitor ? `; totals include ${monitor} W monitor` : ''}.`;
    $('#usageTracked').textContent = activeSec > 0 ? `${formatDuration(activeSec)} tracked` : 'waiting for samples';
  }

  function renderDevice(s, sensorCpu) {
    const sys = s.system || {};
    const gpus = (sys.gpus || []).filter(g => g.type);
    const disks = sys.disks || [];
    const sensorText = sensorCpu === 'rapl' ? 'RAPL package sensor' : 'CPU utilization model';

    $('#sensorTag').textContent = mode === 'demo' ? 'demo' : sensorCpu === 'rapl' ? 'RAPL sensor' : 'modelled';
    const gpuValue = gpus.length ? gpus.map(g => esc(shortGpu(g.name))).join('<br>') : 'Integrated graphics';
    const gpuNote = gpus.length ? gpus.map(g => {
      const bits = [g.type === 'integrated' ? 'integrated' : 'discrete'];
      if (g.vramGB) bits.push(`${g.vramGB} GB`);
      if (g.tdpW) bits.push(`~${g.tdpW} W max`);
      return esc(bits.join(' · '));
    }).join('<br>') : 'shares the CPU package';
    const diskValue = disks.length ? disks.map(d => esc(d.name)).join('<br>') : 'No disks detected';
    const diskNote = disks.length
      ? disks.map(d => esc(`${d.sizeGB} GB · ${d.media}${d.bus ? ' · ' + d.bus : ''}`)).join('<br>')
      : '';
    const memType = sys.memType && sys.memType !== 'Unknown' ? ' ' + esc(sys.memType) : '';
    const cells = [
      ['Processor', esc(sys.cpuShort || sys.cpu || 'Unknown'),
        `${sys.cores || '?'} cores · ${sys.threads || '?'} threads · ${sys.tdpW || '?'} W TDP${sys.socket ? ' · ' + esc(sys.socket) : ''}`],
      ['Graphics', gpuValue, gpuNote],
      ['Memory', `${esc(sys.memGB)} GB${memType}`,
        `${sys.memSpeed ? sys.memSpeed + ' MHz · ' : ''}${sys.memModules || '?'} modules`],
      ['Storage', diskValue, diskNote],
      ['Motherboard', esc(sys.board || 'Unknown'), sys.bios ? `BIOS ${esc(sys.bios)}` : ''],
      ['System & boot', esc(sys.os || sys.platform || 'Windows'),
        `Booted ${formatClock(s.bootTime)} · on ${formatDuration(s.pcUptimeSec || s.uptimeSec)}`],
      ['Max power', `${Math.round(Number(sys.maxDcW) || 0)} W DC`,
        `${Math.round((Number(sys.maxDcW) || 0) / cfg.eff)} W at the wall · ${Math.round(cfg.eff * 100)}% PSU`],
      ['CPU sensor', sensorText, sensorCpu === 'rapl' ? 'measured by the processor' : 'estimated from live CPU load'],
    ];
    $('#deviceGrid').innerHTML = cells.map(([k, v, e]) =>
      `<div class="spec"><span class="k">${k}</span><strong>${v}</strong><em>${e}</em></div>`
    ).join('');
    $('#deviceNote').innerHTML = `<b>Power model:</b> ${sensorCpu === 'rapl'
      ? 'CPU package from RAPL energy counter'
      : 'CPU package modelled from live utilization'}${gpus.some(g => g.type === 'discrete')
      ? ', discrete GPU modelled from TDP and 3D load'
      : ''}, plus RAM, drives, board/fans and ${Math.round(cfg.eff * 100)}% PSU efficiency.`;
  }

  function updateModelNote(s, sensorCpu) {
    const sys = s.system || {};
    const cpuPart = sensorCpu === 'rapl'
      ? `CPU package power comes from RAPL (${esc(sys.cpuShort || sys.cpu || 'CPU')}).`
      : `CPU package power is modelled from live CPU utilization on a ${sys.tdpW || '?'} W ${esc(sys.cpuShort || sys.cpu || 'processor')}.`;
    $('#modelNote').innerHTML = `<b>How watts are calculated:</b> ${cpuPart} Energy totals persist in <code>data.json</code> while Watt Desk runs.`;
  }

  function updateSpecs(s) {
    const sys = s.system || {};
    const gpus = sys.gpus || [];
    const specs = [
      sys.cpuShort || sys.cpu,
      `${sys.memGB || '?'} GB${sys.memType && sys.memType !== 'Unknown' ? ' ' + sys.memType : ''}`,
      `${(sys.disks || []).length || '?'} drives`,
      `${Math.round(cfg.eff * 100)}% PSU`,
    ];
    if (gpus.length) specs.push(shortGpu(gpus[0].name) + (gpus.length > 1 ? ` +${gpus.length - 1}` : ''));
    $('#specs').innerHTML = specs.filter(Boolean).map(t => `<span>${esc(t)}</span>`).join('');
  }

  /* ---------------- slab ladder ---------------- */
  let slabEls = [];
  function buildSlabs() {
    const host = $('#slabs');
    host.innerHTML = SLABS.map((s, i) => {
      const range = i === 0 ? '0–50'
        : i === 1 ? '0–75'
        : `${s.min + 1}–${s.max === Infinity ? '∞' : s.max}`;
      const em = i === 0 ? 'lifeline' : i === 1 ? 'if > 50' : '';
      return `<div class="slab" data-i="${i}">
        <span class="mk"></span>
        <span class="rg">${range} kWh ${em ? `<em>${em}</em>` : ''}</span>
        <span class="rt num">৳${s.rate.toFixed(2)}</span>
        <span class="cur">active</span>
      </div>`;
    }).join('');
    slabEls = $$('.slab', host);
  }

  function renderSlabs(units) {
    const idx = tierIndex(units);
    slabEls.forEach((el, i) => el.classList.toggle('active', i === idx));
  }

  /* ---------------- chart ---------------- */
  function chartPoints(s) {
    const list = s.history || [];
    const monitor = cfg.monitorOn ? (Number(cfg.monitorW) || 0) : 0;
    const now = Date.now();
    return list.map(([t, dc]) => [t, dc / cfg.eff + monitor]).filter(([t]) => now - t <= WINDOW_MS + 2000);
  }

  function drawChart(points) {
    const svg = $('#chart');
    if (!svg) return;
    const box = svg.parentElement;
    const w = Math.max(320, box.clientWidth || 720);
    const h = Math.max(170, box.clientHeight || 200);
    svg.setAttribute('viewBox', `0 0 ${w} ${h}`);

    const padL = 38, padR = 8, padT = 10, padB = 22;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const now = Date.now();
    const first = points.length ? points[0][0] : now;
    const span = Math.max(0, now - first);
    const windowMs = Math.max(5000, Math.min(WINDOW_MS, span * 1.02));
    chartWindowMs = windowMs;
    chartAnchor = now;
    const start = now - windowMs;

    let maxW = 100;
    for (const [, v] of points) maxW = Math.max(maxW, v);
    maxW = Math.max(100, Math.ceil((maxW * 1.12) / 50) * 50);

    const X = t => padL + ((t - start) / windowMs) * plotW;
    const Y = v => padT + (1 - v / maxW) * plotH;

    let out = '';
    for (let i = 0; i <= 4; i++) {
      const v = (maxW / 4) * i;
      const y = Y(v);
      out += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${w - padR}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,${i === 0 ? 0.14 : 0.05})" stroke-width="1"/>`;
      out += `<text x="${padL - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="#58665f" font-size="10" font-family="Segoe UI, sans-serif">${Math.round(v)}</text>`;
    }
    const leftLabel = windowMs < 55000 ? `${Math.round(windowMs / 1000)}s ago` : `${Math.round(windowMs / 60000)} min ago`;
    out += `<text x="${padL}" y="${h - 4}" fill="#58665f" font-size="10" font-family="Segoe UI, sans-serif">${leftLabel}</text>`;
    out += `<text x="${w - padR}" y="${h - 4}" text-anchor="end" fill="#58665f" font-size="10" font-family="Segoe UI, sans-serif">now</text>`;

    if (points.length > 1) {
      const pts = points.map(([t, v]) => [X(t), Y(v)]);
      const line = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(' ');
      const area = `${line} L${pts[pts.length - 1][0].toFixed(1)},${padT + plotH} L${pts[0][0].toFixed(1)},${padT + plotH} Z`;
      out += `<defs><linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="rgba(198,255,74,.24)"/><stop offset="100%" stop-color="rgba(198,255,74,0)"/></linearGradient></defs>`;
      out += `<path d="${area}" fill="url(#areaGrad)"/>`;
      out += `<path d="${line}" fill="none" stroke="#c6ff4a" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
      const last = pts[pts.length - 1];
      out += `<circle cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="3.2" fill="#c6ff4a" stroke="#0a0d0c" stroke-width="1.5"/>`;
    } else {
      out += `<text x="${padL + plotW / 2}" y="${padT + plotH / 2}" text-anchor="middle" fill="#58665f" font-size="12" font-family="Segoe UI, sans-serif">collecting samples…</text>`;
    }
    svg.innerHTML = out;
  }

  /* chart hover */
  const chartBody = $('#chartBody');
  const chartTip = $('#chartTip');
  chartBody.addEventListener('pointermove', (e) => {
    if (!snapshot) return;
    const pts = chartPoints(snapshot);
    if (pts.length < 2) return;
    const rect = chartBody.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const now = Date.now();
    const t = chartAnchor - chartWindowMs + clamp(x / rect.width, 0, 1) * chartWindowMs;
    let best = pts[0];
    for (const p of pts) if (Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p;
    const ago = Math.max(0, Math.round((now - best[0]) / 1000));
    chartTip.innerHTML = `<b>${watts(best[1])} W</b> · ${ago < 2 ? 'now' : ago + 's ago'}`;
    chartTip.style.left = clamp(x, 40, rect.width - 40) + 'px';
    chartTip.style.top = '26px';
    chartTip.classList.add('show');
  });
  chartBody.addEventListener('pointerleave', () => chartTip.classList.remove('show'));

  /* ---------------- actions ---------------- */
  async function triggerBackfill() {
    const btn = $('#backfillBtn');
    btn.disabled = true;
    try {
      const res = await fetch(`${apiBase()}/api/backfill`, { method: 'POST' });
      if (res.ok) {
        const data = await fetchStats();
        adoptLive(data);
        render();
      }
    } catch (_) {} finally {
      btn.disabled = false;
    }
  }

  async function toggleAutostart(enabled) {
    try {
      const res = await fetch(`${apiBase()}/api/autostart`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      if (res.ok) {
        const j = await res.json();
        $('#autostartInput').checked = !!j.autostart;
        if (snapshot) snapshot.autostart = !!j.autostart;
        render();
      }
    } catch (_) {}
  }

  /* ---------------- settings ---------------- */
  const drawer = $('#drawer');
  const scrim = $('#scrim');

  function openDrawer() {
    drawer.classList.add('open');
    scrim.classList.add('open');
    drawer.setAttribute('aria-hidden', 'false');
  }
  function closeDrawer() {
    drawer.classList.remove('open');
    scrim.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
  }

  function syncControls() {
    $('#effInput').value = Number(cfg.eff).toFixed(2);
    $('#monitorOn').checked = !!cfg.monitorOn;
    $('#monitorW').value = cfg.monitorW;
    $('#hoursInput').value = cfg.hours;
    $('#minutesInput').value = cfg.minutes;
    $('#baseKwhInput').value = cfg.baseKwh;
    $('#vatInput').checked = !!cfg.vat;
    $('#rentInput').checked = !!cfg.rent;
  }

  function readTimeInputs() {
    let h = clamp(Math.round(Number($('#hoursInput').value) || 0), 0, 24);
    let m = clamp(Math.round(Number($('#minutesInput').value) || 0), 0, 59);
    if (h >= 24) { h = 24; m = 0; }
    cfg.hours = h; cfg.minutes = m;
    saveCfg(); render();
  }

  function bindSettings() {
    $('#settingsBtn').addEventListener('click', openDrawer);
    $('#openSetup2').addEventListener('click', (e) => { e.preventDefault(); openDrawer(); });
    $('#closeDrawer').addEventListener('click', closeDrawer);
    scrim.addEventListener('click', closeDrawer);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDrawer(); });
    $('#editHours').addEventListener('click', () => { openDrawer(); $('#hoursInput').focus(); });

    $('#backfillBtn').addEventListener('click', triggerBackfill);
    $('#autostartQuickBtn').addEventListener('click', () => toggleAutostart(true));
    $('#autostartInput').addEventListener('change', (e) => toggleAutostart(e.target.checked));

    $('#effInput').addEventListener('change', (e) => {
      cfg.eff = clamp(Number(e.target.value) || 0.85, 0.5, 1); saveCfg(); render();
    });
    $('#monitorOn').addEventListener('change', (e) => {
      cfg.monitorOn = e.target.checked; saveCfg(); render();
    });
    $('#monitorW').addEventListener('input', (e) => {
      cfg.monitorW = clamp(Number(e.target.value) || 0, 0, 500); saveCfg(); render();
    });
    $('#hoursInput').addEventListener('input', readTimeInputs);
    $('#minutesInput').addEventListener('input', readTimeInputs);
    $('#hoursInput').addEventListener('blur', syncControls);
    $('#minutesInput').addEventListener('blur', syncControls);
    $('#baseKwhInput').addEventListener('input', (e) => {
      cfg.baseKwh = clamp(Number(e.target.value) || 0, 0, 5000); saveCfg(); render();
    });
    $('#vatInput').addEventListener('change', (e) => {
      cfg.vat = e.target.checked; saveCfg(); render();
    });
    $('#rentInput').addEventListener('change', (e) => {
      cfg.rent = e.target.checked; saveCfg(); render();
    });
  }

  function bindPeriods() {
    $$('#periodTabs button').forEach(btn => {
      btn.addEventListener('click', () => {
        usagePeriod = btn.dataset.period || 'today';
        $$('#periodTabs button').forEach(b => {
          const on = b === btn;
          b.classList.toggle('is-active', on);
          b.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        if (snapshot) render();
      });
    });
  }

  /* ---------------- loop ---------------- */
  async function poll() {
    try {
      const data = await fetchStats();
      adoptLive(data);
    } catch (_) {
      failures++;
      if (failures >= 2 && mode !== 'demo') startDemo();
    }

    if (mode === 'demo') snapshot = demoSnapshot();

    try { render(); } catch (err) { console.error(err); }

    const next = mode === 'demo' ? 1400 : 1000;
    setTimeout(poll, next);
  }

  function init() {
    buildSlabs();
    syncControls();
    bindSettings();
    bindPeriods();
    renderSlabs(0);
    if (location.hash === '#settings') openDrawer();
    window.addEventListener('resize', () => { if (snapshot) render(); });
    poll();

    setInterval(() => {
      if (mode !== 'demo') return;
      if (Date.now() - lastRender < 700) return;
      lastRender = Date.now();
      snapshot = demoSnapshot();
      render();
    }, 1000);
  }

  init();
})();
