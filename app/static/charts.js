/* Dependency-free SVG charts: night timeline (hypnogram + overlays) and history trend. */
const NS = 'http://www.w3.org/2000/svg';
const COLORS = { Awake: 'var(--awake)', NREM: 'var(--nrem)', REM: 'var(--rem)', Deep: 'var(--deep)' };
// deep NREM (estimate, ring nights only) gets its own row under NREM
const shown = e => (e.stage === 'NREM' && e.deep > 0 ? 'Deep' : e.stage);

function el(tag, attrs = {}, parent) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
const hhmm = t => t.toTimeString().slice(0, 5);

// The night timeline. A view window [view.a, view.b] (ms) decides what is drawn: zoom with
// the + / - buttons, presets, Ctrl+scroll or a pinch, drag the chart (or the overview strip
// below it) to scroll, Shift+drag to select a range, double-click to zoom in.
const PANEL_DEFS = [
  { key: 'hyp', label: 'Stage' },
  { key: 'mask', h: 18, label: 'Mask (machine)', fixed: true },
  { key: 'flow', h: 120, label: 'Flow L/min (up = breathing in)', color: 'var(--line3)', flow: true },
  { key: 'hr', h: 100, label: 'Pulse bpm', color: 'var(--line1)' },
  { key: 'spo2', h: 85, label: 'SpO₂ %', color: 'var(--line2)', min: 85, max: 100 },
  { key: 'resp_rate', h: 85, label: 'Breaths/min', color: 'var(--line3)', also: 'resp_rate_dev' },
  { key: 'breath_cv', h: 80, label: 'Breath irregularity', color: 'var(--rem)' },
  { key: 'tidal_vol', h: 70, label: 'Tidal volume mL (machine)', color: 'var(--line3)', off: true },
  { key: 'minute_vent', h: 70, label: 'Minute ventilation L/min (machine)', color: 'var(--line2)', off: true },
  { key: 'ie', h: 70, label: 'Ti / Te', color: 'var(--ev-ua)', off: true },
  { key: 'steady_idx', h: 75, label: 'Steady breathing (lower = steadier; shaded = steady 1+ min)',
    color: 'var(--nrem)', off: true, max: 30, flagKey: 'steady' },
  { key: 'pressure', h: 75, label: 'Pressure cmH₂O', color: 'var(--ev-oa)' },
  { key: 'leak', h: 65, label: 'Leak L/min', color: 'var(--ev-ua)', bars: true },
  { key: 'leak_excess', h: 60, label: 'Leak above tonight\'s floor L/min', color: 'var(--ev-ua)', bars: true, off: true },
  { key: 'flow_lim', h: 55, label: 'Flow limitation', color: 'var(--ev-h)', bars: true },
  { key: 'motion', h: 60, label: 'Motion', color: 'var(--awake)', bars: true },
];
const SPANS = [[30 * 60e3, '30 min'], [3600e3, '1 h'], [2 * 3600e3, '2 h'], [4 * 3600e3, '4 h']];
const TICK_MIN = [1, 2, 5, 10, 15, 30, 60, 120, 180];

function renderNight(host, d) {
  const ep = d.epochs.map(e => ({ ...e, t: new Date(e.t), st: shown(e),
    ie: e.ti && e.te ? e.ti / e.te : null }));
  const hasDeep = ep.some(e => e.deep != null);
  const ROWS = hasDeep ? ['Awake', 'REM', 'NREM', 'Deep'] : ['Awake', 'REM', 'NREM'];
  if (!ep.length) return;
  const epochMs = d.epoch_s * 1000;
  const t0 = ep[0].t.getTime(), t1 = ep[ep.length - 1].t.getTime() + epochMs;
  const full = t1 - t0, MIN_SPAN = Math.min(5 * 60e3, full);
  const events = d.events.map(e => ({ ...e, t: new Date(e.t) }));
  const machine = (d.summary && d.summary.machine && d.summary.machine.sessions || [])
    .map(s => [new Date(s.on).getTime(), new Date(s.off).getTime()]);
  const has = k => ep.some(e => e[k] != null);

  // runs of the same stage, so a zoomed view draws only what it can see
  const runs = [];
  for (let i = 0; i < ep.length;) {
    let j = i; while (j < ep.length && ep[j].st === ep[i].st) j++;
    runs.push({ s: ep[i].st, a: ep[i].t.getTime(), b: ep[j - 1].t.getTime() + epochMs });
    i = j;
  }
  // mask off and back on: gaps without CPAP flow between the night's first and last session
  const maskOff = [];
  {
    const on = ep.map(e => e.flow_present === 1);
    const first = on.indexOf(true), last = on.lastIndexOf(true);
    for (let i = first; first >= 0 && i < last; i++) {
      if (on[i]) continue;
      let j = i; while (j < last && !on[j]) j++;
      maskOff.push([ep[i].t.getTime(), ep[j - 1].t.getTime() + epochMs]);
      i = j;
    }
  }
  const lgMask = document.querySelector('.legend .lg-maskoff');
  if (lgMask) lgMask.style.display = maskOff.length ? '' : 'none';

  // which channels exist, and which of them the viewer has switched on (remembered)
  const avail = PANEL_DEFS.filter(p => p.key === 'hyp' ||
    (p.key === 'mask' ? machine.length : p.flow ? d.has_resmed : has(p.key)));
  let pref = {};
  try { pref = JSON.parse(localStorage.getItem('tl-channels') || '{}'); } catch (e) { /* private mode */ }
  const on = p => p.key === 'hyp' || (p.key in pref ? pref[p.key] : !p.off);
  // Panel heights. Each channel has a base height; the fewer channels are on, the taller they
  // all get: by sqrt(reference count / count on), so every channel removed adds a little, and
  // when what is left fits the window, they grow to fill about 80% of its height (up to 3x).
  // Dragging the grip under the chart scales the whole result (remembered).
  let scale = 1;
  try { localStorage.removeItem('tl-height'); scale = +localStorage.getItem('tl-scale') || 1; } catch (e) { /* private mode */ }
  const NREF = Math.max(1, avail.filter(p => p.key !== 'hyp' && !p.fixed && !p.off).length);
  const panels = () => {
    const P = avail.filter(on).map(p => ({ ...p, base: p.h || (hasDeep ? 170 : 140) }));
    const data = P.filter(p => p.key !== 'hyp' && !p.fixed).length;
    const fixedH = P.filter(p => p.fixed).reduce((a, p) => a + p.base, 0);
    const flex = P.filter(p => !p.fixed).reduce((a, p) => a + p.base, 0) || 1;
    const room = Math.max(380, window.innerHeight * 0.8) - fixedH - P.length * gap - 24;
    const f = Math.min(3, Math.max(1, Math.sqrt(NREF / Math.max(1, data)), room / flex)) * scale;
    return P.map(p => ({ ...p, h: p.fixed ? p.base
      : Math.max(30, Math.round(p.key === 'hyp' ? Math.min(p.base * f, 320 * scale) : p.base * f)) }));
  };
  for (const p of avail) {  // fixed y range per channel, so scrolling does not rescale it
    if (p.key === 'hyp' || p.key === 'mask') continue;
    if (p.flow) { p.lo = -60; p.hi = 60; continue; }  // until the first flow arrives
    const vals = ep.map(e => e[p.key]).filter(v => v != null);
    let lo = p.min ?? Math.min(...vals), hi = p.max ?? Math.max(...vals);
    if (p.also) { const v2 = ep.map(e => e[p.also]).filter(v => v != null); if (v2.length) { lo = Math.min(lo, ...v2); hi = Math.max(hi, ...v2); } }
    if (p.bars) lo = 0;
    if (hi - lo < 1e-6) hi = lo + 1;
    p.lo = lo; p.hi = hi;
  }

  // ---- structure: toolbar, chart, overview strip
  host.innerHTML = '';
  const coarse = window.matchMedia && matchMedia('(pointer: coarse)').matches;
  const bar = document.createElement('div'); bar.className = 'tl-bar';
  bar.innerHTML = `<div class="tl-btns" role="group" aria-label="Timeline zoom and scroll">
      <button type="button" data-act="back" title="Scroll back" aria-label="Scroll back">◀</button>
      <button type="button" data-act="fwd" title="Scroll forward" aria-label="Scroll forward">▶</button>
      <button type="button" data-act="out" title="Zoom out" aria-label="Zoom out">−</button>
      <button type="button" data-act="in" title="Zoom in" aria-label="Zoom in">+</button>
      ${SPANS.filter(([ms]) => ms < full * 0.95).map(([ms, l]) => `<button type="button" class="chip" data-span="${ms}">${l}</button>`).join('')}
      <button type="button" class="chip" data-span="all">Whole night</button></div>
    <span class="tl-range" aria-live="polite"></span>
    <details class="tl-chan"><summary>Channels</summary><div class="tl-chlist"></div></details>`;
  const main = document.createElement('div'); main.className = 'tl-main'; main.tabIndex = 0;
  main.setAttribute('aria-label', 'Night timeline. Arrow keys scroll, plus and minus zoom.');
  const mini = document.createElement('div'); mini.className = 'tl-mini';
  const hint = document.createElement('p'); hint.className = 'muted small tl-hint';
  hint.textContent = coarse ? 'Pinch to zoom · drag sideways to scroll · tap for values · drag the strip below'
    : 'Ctrl + scroll or pinch to zoom · drag to scroll · Shift + drag to select a range · double-click to zoom in · arrow keys scroll · fewer channels = taller panels · drag the bar under the chart to scale them';
  const grip = document.createElement('div'); grip.className = 'tl-grip';
  grip.title = 'Drag to make every panel taller or shorter · double-click to reset';
  grip.setAttribute('role', 'separator'); grip.setAttribute('aria-orientation', 'horizontal');
  host.append(bar, main, grip, mini, hint);
  grip.addEventListener('pointerdown', e => {
    const y = e.clientY, h0 = H, s0 = scale;
    grip.setPointerCapture(e.pointerId); grip.classList.add('dragging');
    const mv = ev => { scale = Math.max(0.5, Math.min(3, s0 * (h0 + ev.clientY - y) / h0)); schedule(); };
    const up = () => {
      grip.classList.remove('dragging');
      grip.removeEventListener('pointermove', mv); grip.removeEventListener('pointerup', up); grip.removeEventListener('pointercancel', up);
      try { localStorage.setItem('tl-scale', scale.toFixed(3)); } catch (err) { /* ignore */ }
    };
    grip.addEventListener('pointermove', mv); grip.addEventListener('pointerup', up); grip.addEventListener('pointercancel', up);
    e.preventDefault();
  });
  grip.addEventListener('dblclick', () => {
    scale = 1;
    try { localStorage.removeItem('tl-scale'); } catch (err) { /* ignore */ }
    schedule();
  });
  const tip = document.createElement('div'); tip.className = 'tip';
  const chlist = bar.querySelector('.tl-chlist');
  for (const p of avail.filter(p => p.key !== 'hyp')) {
    const lb = document.createElement('label');
    lb.innerHTML = `<input type="checkbox" ${on(p) ? 'checked' : ''}> ${p.label}`;
    lb.firstElementChild.addEventListener('change', e => {
      pref[p.key] = e.target.checked;
      try { localStorage.setItem('tl-channels', JSON.stringify(pref)); } catch (err) { /* ignore */ }
      schedule();
    });
    chlist.appendChild(lb);
  }

  // ---- view window
  let view = { a: t0, b: t1 };
  const clampSpan = s => Math.min(full, Math.max(MIN_SPAN, s));
  function setView(a, b) {
    const span = clampSpan(b - a);
    a = Math.min(Math.max(t0, (a + b) / 2 - span / 2), t1 - span);
    view = { a, b: a + span };
    schedule();
  }
  const span = () => view.b - view.a;
  function zoomAt(t, f) {
    const s = span(), ns = clampSpan(s * f), r = (t - view.a) / s;
    setView(t - r * ns, t - r * ns + ns);
  }
  function zoomCentered(f) { zoomAt((view.a + view.b) / 2, f); }
  function setSpan(ms) { const c = (view.a + view.b) / 2; setView(c - ms / 2, c + ms / 2); }
  const pan = frac => setView(view.a + span() * frac, view.b + span() * frac);
  bar.addEventListener('click', e => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.act === 'back') pan(-0.8);
    else if (b.dataset.act === 'fwd') pan(0.8);
    else if (b.dataset.act === 'in') zoomCentered(1 / 1.6);
    else if (b.dataset.act === 'out') zoomCentered(1.6);
    else if (b.dataset.span === 'all') setView(t0, t1);
    else if (b.dataset.span) setSpan(+b.dataset.span);
  });
  // other parts of the page (the wake-up table) can point the timeline at a moment
  host.zoomTo = (t, ms = 30 * 60e3) => { setSpan(ms); const c = new Date(t).getTime(); setView(c - span() / 2, c + span() / 2); host.scrollIntoView({ block: 'center', behavior: 'smooth' }); };

  // ---- flow: fetched for the window on screen (plus a margin), summarised by the server
  const flowP = avail.find(p => p.flow);
  let flowData = null, flowBusy = false, flowTimer = null, flowRange = false;
  const isoLocal = t => { const z = new Date(t - new Date(t).getTimezoneOffset() * 60000); return z.toISOString().slice(0, 19); };
  async function loadFlow(a, b, points) {
    const q = `start=${isoLocal(a)}&end=${isoLocal(b)}&points=${points}`;
    const r = await fetch(`/api/nights/${d.id}/flow?${q}`);
    if (!r.ok) return null;
    const j = await r.json();
    return { a, b, ms: (b - a) / points, segs: j.segments.map(s => ({ t: new Date(s.start).getTime(), step: s.step_ms, lo: s.lo, hi: s.hi })) };
  }
  function wantFlow() {  // fetch when the view leaves what we hold, or is much finer than it
    if (!flowP || !on(flowP) || flowBusy) return;
    const s = span(), have = flowData;
    if (have && view.a >= have.a && view.b <= have.b && s * 2.5 >= have.b - have.a) return;
    clearTimeout(flowTimer);
    flowTimer = setTimeout(async () => {
      flowBusy = true;
      try {
        const a = Math.max(t0, view.a - s / 2), b = Math.min(t1, view.b + s / 2);
        if (!flowRange) {  // a fixed scale for the night, from its largest breaths
          flowRange = true;
          const w = await loadFlow(t0, t1, 600);
          const m = w ? Math.max(20, ...w.segs.flatMap(g => g.hi.concat(g.lo).map(Math.abs))) : 60;
          flowP.hi = Math.ceil(m / 10) * 10; flowP.lo = -flowP.hi;
        }
        flowData = await loadFlow(a, b, Math.min(4000, Math.round(pw * (b - a) / s)));
      } catch (e) { /* offline or no flow files: the panel stays empty */ }
      flowBusy = false;
      schedule();
    }, 120);
  }

  const L = 56, R = 12, gap = 10;
  let W = 320, pw = 264, H = 0;
  const x = t => L + (t - view.a) / (view.b - view.a) * pw;
  const tAt = px => view.a + (px - L) / pw * span();

  function tickStep() {  // the smallest standard step that keeps labels ~70 px apart
    const per = span() / 60e3 * 70 / pw;
    return (TICK_MIN.find(m => m >= per) || 360) * 60e3;
  }

  function draw() {
    W = Math.max(main.clientWidth, 320); pw = W - L - R;
    const P = panels();
    H = P.reduce((a, p) => a + p.h + gap, 0) + 24;
    main.querySelector('svg')?.remove();
    const svg = el('svg', { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: 'tl' });
    main.prepend(svg);
    const defs = el('defs', {}, svg);
    el('rect', { x: L, y: 0, width: pw, height: H }, el('clipPath', { id: 'plotclip' }, defs));
    const ia = Math.max(0, Math.floor((view.a - t0) / epochMs) - 1);
    const ib = Math.min(ep.length, Math.ceil((view.b - t0) / epochMs) + 2);
    const vis = ep.slice(ia, ib);
    const inView = (a, b) => b >= view.a && a <= view.b;
    let y0 = 0;
    for (const p of P) {
      p.y = y0;
      el('rect', { x: L, y: y0, width: pw, height: p.h, class: 'pbg' }, svg);
      const g = el('g', { 'clip-path': 'url(#plotclip)' }, svg);
      if (p.key !== 'hyp') el('text', { x: L + 6, y: y0 + 11, class: 'plabel' }, svg).textContent = p.label;
      if (p.key === 'hyp') {
        const rh = p.h / ROWS.length;
        ROWS.forEach((s, i) =>
          (el('text', { x: L - 6, y: y0 + rh * i + rh / 2 + 4, class: 'axis end' }, svg).textContent = s));
        for (const r of runs) {
          if (!inView(r.a, r.b)) continue;
          el('rect', { x: x(r.a), y: y0 + ROWS.indexOf(r.s) * rh + 2, width: Math.max(1, x(r.b) - x(r.a)),
            height: rh - 4, fill: COLORS[r.s], rx: 2 }, g);
        }
        // what you logged as awake: a band along the Awake row
        for (const w of (d.wake_log?.entries || [])) {
          const a = Math.max(t0, new Date(w.start).getTime()), b = Math.min(t1, new Date(w.end).getTime());
          if (b <= a || !inView(a, b)) continue;
          const r = el('rect', { x: x(a), y: y0 + 1, width: Math.max(2, x(b) - x(a)), height: 4, class: 'logged', rx: 2 }, g);
          el('title', {}, r).textContent = `You: awake ${w.start.slice(11, 16)}–${w.end.slice(11, 16)}`;
        }
        // arousals (still asleep): triangles under the Awake row, coloured by likely cause.
        // Nights analysed before causes existed only have the per-epoch flag: plain ticks.
        const arLayer = el('g', { class: 'arlayer' + (showArousals ? '' : ' hidden') }, g);
        const arEvents = events.filter(e => e.source === 'arousal' && inView(e.t, e.t));
        if (events.some(e => e.source === 'arousal')) for (const e of arEvents) {
          const xa = x(e.t.getTime()), c = arCause(e.kind);
          const ag = el('g', { class: 'ar a-' + c }, arLayer);
          el('path', { d: `M${xa - 4},${y0 + rh - 10} L${xa + 4},${y0 + rh - 10} L${xa},${y0 + rh - 2} Z`, class: 'artri' }, ag);
          el('title', {}, ag).textContent = `Arousal ${e.t.toTimeString().slice(0, 8)}: ${AR_LABEL[c]}`;
        } else for (const e of vis) if (e.arousal > 0) {
          const t = el('rect', { x: x(e.t.getTime()), y: y0 + rh - 9, width: Math.max(1.5, x(e.t.getTime() + epochMs) - x(e.t.getTime())),
            height: 7, class: 'arousaltick' }, arLayer);
          el('title', {}, t).textContent = `Arousal ${e.t.toTimeString().slice(0, 5)}: still asleep`;
        }
      } else if (p.flow) {
        const yf = v => y0 + p.h / 2 - Math.max(-1, Math.min(1, v / p.hi)) * p.h / 2;
        el('line', { x1: L, x2: L + pw, y1: yf(0), y2: yf(0), class: 'grid' }, svg);
        el('text', { x: L - 6, y: y0 + 10, class: 'axis end' }, svg).textContent = p.hi;
        el('text', { x: L - 6, y: y0 + p.h - 2, class: 'axis end' }, svg).textContent = p.lo;
        for (const sg of (flowData ? flowData.segs : [])) {
          const n = sg.lo.length;
          if (sg.t + n * sg.step < view.a || sg.t > view.b) continue;
          const i0 = Math.max(0, Math.floor((view.a - sg.t) / sg.step) - 1), i1 = Math.min(n, Math.ceil((view.b - sg.t) / sg.step) + 2);
          if (sg.hi) {  // summarised: a band from each bucket's lowest to its highest value
            let up = '', dn = '';
            for (let i = i0; i < i1; i++) {
              const px = x(sg.t + i * sg.step).toFixed(1);
              up += (up ? 'L' : 'M') + px + ',' + yf(sg.hi[i]).toFixed(1);
              dn = 'L' + px + ',' + yf(sg.lo[i]).toFixed(1) + dn;
            }
            if (up) el('path', { d: up + dn + 'Z', class: 'flowenv', fill: p.color }, g);
          } else {  // raw samples
            let dstr = '';
            for (let i = i0; i < i1; i++) dstr += (dstr ? 'L' : 'M') + x(sg.t + i * sg.step).toFixed(1) + ',' + yf(sg.lo[i]).toFixed(1);
            if (dstr) el('path', { d: dstr, fill: 'none', stroke: p.color, 'stroke-width': 1.2 }, g);
          }
        }
        if (!flowData) el('text', { x: L + pw / 2, y: y0 + p.h / 2 + 4, class: 'axis mid' }, svg).textContent = 'loading flow…';
      } else if (p.key === 'mask') {
        // the machine's own mask-on / mask-off instants (STR.edf)
        for (const [a, b] of machine) {
          if (!inView(a, b)) continue;
          const r = el('rect', { x: x(a), y: y0 + 3, width: Math.max(1, x(b) - x(a)), height: p.h - 6, class: 'maskon', rx: 2 }, g);
          el('title', {}, r).textContent = `Mask on ${hhmm(new Date(a))} → off ${hhmm(new Date(b))}`;
        }
      } else {
        // SpO2 desaturations (ring): ticks along the bottom of the SpO2 panel itself
        if (p.key === 'spo2') for (const e of events) if (e.source === 'o2ring' && inView(e.t, e.t))
          el('line', { x1: x(e.t), x2: x(e.t), y1: y0 + p.h - 6, y2: y0 + p.h, class: 'desattick' }, g);
        const pad = p.bars ? 0 : (p.hi - p.lo) * 0.08;
        const yy = v => y0 + p.h - ((Math.min(Math.max(v, p.lo), p.hi) - p.lo + pad) / (p.hi - p.lo + 2 * pad)) * p.h;
        el('text', { x: L - 6, y: y0 + 10, class: 'axis end' }, svg).textContent = +p.hi.toFixed(p.hi < 2 ? 2 : 0);
        el('text', { x: L - 6, y: y0 + p.h - 2, class: 'axis end' }, svg).textContent = +p.lo.toFixed(p.lo < 2 && p.lo > 0 ? 2 : 0);
        if (p.flagKey) {  // shaded where the flag is set
          for (let i = 0; i < vis.length;) {
            if (!(vis[i][p.flagKey] > 0)) { i++; continue; }
            let j = i; while (j < vis.length && vis[j][p.flagKey] > 0) j++;
            const a = vis[i].t.getTime(), b = vis[j - 1].t.getTime() + epochMs;
            el('rect', { x: x(a), y: y0, width: Math.max(1, x(b) - x(a)), height: p.h, class: 'flagband' }, g);
            i = j;
          }
        }
        if (p.bars) {
          for (const e of vis) if (e[p.key]) el('rect', { x: x(e.t.getTime()), y: yy(e[p.key]),
            width: Math.max(1, x(e.t.getTime() + epochMs) - x(e.t.getTime())), height: y0 + p.h - yy(e[p.key]),
            fill: p.color, opacity: .8 }, g);
        } else {
          for (const [key, dash] of [[p.key, null], [p.also, '4 3']]) {
            if (!key) continue;
            let dstr = '', pen = false;
            for (const e of vis) {
              const v = e[key];
              if (v == null) { pen = false; continue; }
              dstr += (pen ? 'L' : 'M') + x(e.t.getTime() + epochMs / 2).toFixed(1) + ',' + yy(v).toFixed(1);
              pen = true;
            }
            if (dstr) el('path', { d: dstr, fill: 'none', stroke: p.color, 'stroke-width': dash ? 1.1 : 1.4,
              ...(dash ? { 'stroke-dasharray': dash, opacity: .75 } : {}) }, g);
          }
        }
      }
      y0 += p.h + gap;
    }
    const g = el('g', { 'clip-path': 'url(#plotclip)' }, svg);
    // mask off and back on: gaps without CPAP flow between the night's first and last session
    for (const [a, b] of maskOff) {
      if (!inView(a, b)) continue;
      const mg = el('g', { class: 'maskoff' }, g);
      el('rect', { x: x(a), y: 0, width: Math.max(2, x(b) - x(a)), height: y0 - gap }, mg);
      const mins = (b - a) / 60e3;
      el('title', {}, mg).textContent = `Mask off ${hhmm(new Date(a))}–${hhmm(new Date(b))}` +
        ` (${mins < 1 ? '<1' : Math.round(mins)} min)`;
    }
    // time axis (steps adapt to the zoom)
    const step = tickStep(), tz = new Date(view.a).getTimezoneOffset() * 60000;
    for (let t = Math.ceil((view.a - tz) / step) * step + tz; t <= view.b; t += step) {
      el('line', { x1: x(t), x2: x(t), y1: 0, y2: y0 - gap, class: 'grid' }, g);
      el('text', { x: x(t), y: y0 + 8, class: 'axis mid' }, svg).textContent = hhmm(new Date(t));
    }
    // ResMed events: full-height lines across every panel, coloured by type
    const evLayer = el('g', { class: 'evlayer' + (showEvents ? '' : ' hidden') }, g);
    for (const e of events) {
      if (e.source !== 'resmed' || !inView(e.t.getTime(), e.t.getTime() + e.duration_s * 1000)) continue;
      const xa = x(e.t.getTime()), xb = x(e.t.getTime() + e.duration_s * 1000);
      const eg = el('g', { class: 'ev ' + evClass(e.kind) }, evLayer);
      if (xb - xa >= 2) el('rect', { x: xa, y: 0, width: xb - xa, height: y0 - gap, class: 'evband' }, eg);
      el('line', { x1: xa, x2: xa, y1: 0, y2: y0 - gap, class: 'evline' }, eg);
      el('title', {}, eg).textContent = `${e.t.toTimeString().slice(0, 8)} ${e.kind} (${Math.round(e.duration_s)} s)`;
    }
    cross = el('line', { y1: 0, y2: y0 - gap, class: 'cross', visibility: 'hidden' }, svg);
    selRect = null;
    if (!tip.parentNode) main.appendChild(tip);
    drawMini();
    wantFlow();
    bar.querySelector('.tl-range').textContent = `${hhmm(new Date(view.a))} – ${hhmm(new Date(view.b))} · ${fmtSpan(span())}`;
    const whole = span() >= full - 1;
    bar.querySelectorAll('.chip').forEach(b => {
      const ms = b.dataset.span === 'all' ? full : +b.dataset.span;
      b.classList.toggle('active', Math.abs(span() - ms) < Math.max(ms * 0.02, 1000) || (b.dataset.span === 'all' && whole));
    });
    bar.querySelector('[data-act=out]').disabled = whole;
    bar.querySelector('[data-act=in]').disabled = span() <= MIN_SPAN + 1;
    bar.querySelector('[data-act=back]').disabled = view.a <= t0;
    bar.querySelector('[data-act=fwd]').disabled = view.b >= t1;
    main.classList.toggle('zoomed', !whole);
  }
  const fmtSpan = ms => { const m = Math.round(ms / 60e3); return m >= 60 ? `${Math.floor(m / 60)} h${m % 60 ? ' ' + (m % 60) + ' min' : ''}` : `${m} min`; };

  // ---- overview strip: the whole night with the visible window as a brush
  const mx = t => L + (t - t0) / full * pw;
  const mt = px => t0 + (px - L) / pw * full;
  function drawMini() {
    mini.querySelector('svg')?.remove();
    const mh = 34, svg = el('svg', { viewBox: `0 0 ${W} ${mh + 16}`, width: W, height: mh + 16, class: 'tl-mini-svg' });
    mini.prepend(svg);
    el('rect', { x: L, y: 0, width: pw, height: mh, class: 'pbg' }, svg);
    const rh = mh / ROWS.length;
    for (const r of runs) el('rect', { x: mx(r.a), y: ROWS.indexOf(r.s) * rh + 1, width: Math.max(1, mx(r.b) - mx(r.a)),
      height: rh - 1, fill: COLORS[r.s], opacity: .85 }, svg);
    for (const e of events) if (e.source === 'resmed')
      el('line', { x1: mx(e.t.getTime()), x2: mx(e.t.getTime()), y1: mh - 5, y2: mh, class: 'evline mini-ev' }, svg);
    const hour = 3600e3, tz = new Date(t0).getTimezoneOffset() * 60000;
    for (let t = Math.ceil((t0 - tz) / hour) * hour + tz; t <= t1; t += hour)
      el('text', { x: mx(t), y: mh + 12, class: 'axis mid' }, svg).textContent = hhmm(new Date(t));
    const a = mx(view.a), b = mx(view.b);
    // dim what is out of view, outline what is in it
    el('rect', { x: L, y: 0, width: Math.max(0, a - L), height: mh, class: 'dim' }, svg);
    el('rect', { x: b, y: 0, width: Math.max(0, L + pw - b), height: mh, class: 'dim' }, svg);
    el('rect', { x: a, y: 0, width: Math.max(2, b - a), height: mh, class: 'brush' }, svg);
    for (const hx of [a, b]) el('rect', { x: hx - 3, y: 4, width: 6, height: mh - 8, rx: 2, class: 'handle' }, svg);
  }
  function dragMini(e) {
    const r = mini.getBoundingClientRect(), px = e.clientX - r.left;
    if (px < L - 4 || px > W - R + 4) return;
    const a = mx(view.a), b = mx(view.b);
    let mode = 'move';
    if (span() < full - 1 && Math.abs(px - a) <= 9) mode = 'left';
    else if (span() < full - 1 && Math.abs(px - b) <= 9) mode = 'right';
    else if (!(px > a && px < b)) setView(mt(px) - span() / 2, mt(px) + span() / 2);  // click outside: jump there
    const start = { px: e.clientX, a: view.a, b: view.b };
    mini.setPointerCapture(e.pointerId);
    const mv = ev => {
      const dt = (ev.clientX - start.px) / pw * full;
      if (mode === 'move') setView(start.a + dt, start.b + dt);
      else if (mode === 'left') setView(Math.min(start.a + dt, start.b - MIN_SPAN), start.b);
      else setView(start.a, Math.max(start.b + dt, start.a + MIN_SPAN));
    };
    const up = () => { mini.removeEventListener('pointermove', mv); mini.removeEventListener('pointerup', up); mini.removeEventListener('pointercancel', up); };
    mini.addEventListener('pointermove', mv); mini.addEventListener('pointerup', up); mini.addEventListener('pointercancel', up);
    e.preventDefault();
  }
  mini.addEventListener('pointerdown', dragMini);

  // ---- chart interaction: drag = scroll, pinch / Ctrl+scroll = zoom, Shift+drag = select
  let cross = null, selRect = null, hover = true;
  const pointers = new Map();
  let gesture = null;
  const pxOf = e => e.clientX - main.getBoundingClientRect().left;
  function showTip(px, clientY) {
    if (px < L || px > W - R) return hideTip();
    const t = tAt(px);
    const e = ep[Math.min(ep.length - 1, Math.max(0, Math.floor((t - t0) / epochMs)))];
    cross.setAttribute('x1', px); cross.setAttribute('x2', px); cross.setAttribute('visibility', 'visible');
    const f = (v, n = 0) => v == null ? '–' : (+v).toFixed(n);
    const near = events.filter(v => Math.abs(v.t - t) < Math.max(60e3, span() / 200)).map(v => v.kind);
    tip.innerHTML = `<b>${e.t.toTimeString().slice(0, 8)}</b> <span class="pill ${e.st.toLowerCase()}">${e.st}</span><br>` +
      `HR ${f(e.hr)} · SpO₂ ${f(e.spo2)} · RR ${f(e.resp_rate, 1)}${e.resp_rate_dev != null ? ` (machine ${f(e.resp_rate_dev, 1)})` : ''}<br>` +
      `irreg ${f(e.breath_cv, 2)} · motion ${f(e.motion)}` +
      (e.ti != null ? `<br>Ti ${f(e.ti, 1)} s · Te ${f(e.te, 1)} s${e.tidal_vol != null ? ` · Vt ${f(e.tidal_vol)} mL · MV ${f(e.minute_vent, 1)}` : ''}` : '') +
      (e.steady_idx != null ? `<br>steadiness ${f(e.steady_idx, 1)}${e.steady > 0 ? ' · steady' : ''}` : '') +
      (e.pressure != null ? `<br>pressure ${f(e.pressure, 1)} · leak ${f(e.leak)} L/min${e.leak_excess != null ? ` (+${f(e.leak_excess)})` : ''} · flow lim ${f(e.flow_lim, 2)}` : '') +
      (near.length ? `<br>${near.join(', ')}` : '');
    tip.style.display = 'block';
    const r = main.getBoundingClientRect();
    tip.style.left = Math.max(0, Math.min(px + 12, main.clientWidth - 190)) + 'px';
    tip.style.top = Math.max(0, clientY - r.top + 12) + 'px';
  }
  function hideTip() { cross?.setAttribute('visibility', 'hidden'); tip.style.display = 'none'; }

  main.addEventListener('pointerdown', e => {
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    main.setPointerCapture(e.pointerId);
    hideTip();
    if (pointers.size === 2) {  // pinch
      const [p, q] = [...pointers.values()];
      gesture = { kind: 'pinch', d: Math.abs(p.x - q.x) || 1, a: view.a, b: view.b,
        t: tAt((p.x + q.x) / 2 - main.getBoundingClientRect().left) };
    } else if (e.pointerType === 'mouse' && e.shiftKey) {
      gesture = { kind: 'select', x0: pxOf(e) };
    } else {
      gesture = { kind: 'drag', x: e.clientX, a: view.a, b: view.b, moved: false, py: e.clientY };
    }
  });
  main.addEventListener('pointermove', e => {
    if (!pointers.has(e.pointerId)) { if (e.pointerType === 'mouse') showTip(pxOf(e), e.clientY); return; }
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (!gesture) return;
    if (gesture.kind === 'pinch' && pointers.size >= 2) {
      const [p, q] = [...pointers.values()];
      const f = gesture.d / (Math.abs(p.x - q.x) || 1);
      const ns = clampSpan((gesture.b - gesture.a) * f), r = (gesture.t - gesture.a) / (gesture.b - gesture.a);
      setView(gesture.t - r * ns, gesture.t - r * ns + ns);
    } else if (gesture.kind === 'drag') {
      const dx = e.clientX - gesture.x;
      if (Math.abs(dx) > 3) gesture.moved = true;
      if (gesture.moved) {
        const dt = -dx / pw * (gesture.b - gesture.a);
        setView(gesture.a + dt, gesture.b + dt);
        main.classList.add('dragging');
      }
    } else if (gesture.kind === 'select') {
      const svg = main.querySelector('svg'), x1 = Math.min(Math.max(pxOf(e), L), W - R), x0 = Math.min(Math.max(gesture.x0, L), W - R);
      if (!selRect || !selRect.isConnected) selRect = el('rect', { y: 0, height: H - 24, class: 'sel' }, svg);
      selRect.setAttribute('x', Math.min(x0, x1)); selRect.setAttribute('width', Math.abs(x1 - x0));
    }
  });
  const end = e => {
    pointers.delete(e.pointerId);
    main.classList.remove('dragging');
    if (gesture && gesture.kind === 'select' && e.type === 'pointerup') {
      const a = tAt(Math.min(gesture.x0, pxOf(e))), b = tAt(Math.max(gesture.x0, pxOf(e)));
      if ((b - a) / span() * pw > 12) setView(a, b); else schedule();
    } else if (gesture && gesture.kind === 'drag' && !gesture.moved && e.type === 'pointerup' && e.pointerType !== 'mouse') {
      showTip(pxOf(e), e.clientY);  // a tap on a touch screen shows the values
    }
    if (pointers.size === 0) gesture = null;
    else if (pointers.size === 1) {  // a finger lifted after a pinch: carry on dragging with the other
      const [p] = [...pointers.values()];
      gesture = { kind: 'drag', x: p.x, a: view.a, b: view.b, moved: true, py: p.y };
    }
  };
  main.addEventListener('pointerup', end); main.addEventListener('pointercancel', end);
  main.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse' && !pointers.size) hideTip(); });
  main.addEventListener('wheel', e => {
    if (e.ctrlKey || e.metaKey) {  // Ctrl + scroll (and a trackpad pinch) zooms around the pointer
      e.preventDefault();
      zoomAt(tAt(pxOf(e)), Math.exp(e.deltaY * 0.0025));
    } else if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) {  // sideways scroll
      e.preventDefault();
      pan((e.deltaX || e.deltaY) / pw);
    }  // a plain scroll stays page scroll
  }, { passive: false });
  main.addEventListener('dblclick', e => { const px = pxOf(e); if (px >= L) zoomAt(tAt(px), e.shiftKey ? 2 : 0.5); });
  main.addEventListener('keydown', e => {
    const k = e.key;
    if (k === 'ArrowLeft') pan(-0.25); else if (k === 'ArrowRight') pan(0.25);
    else if (k === 'PageUp') pan(-0.9); else if (k === 'PageDown') pan(0.9);
    else if (k === '+' || k === '=') zoomCentered(1 / 1.6); else if (k === '-' || k === '_') zoomCentered(1.6);
    else if (k === 'Home') setView(t0, t1); else return;
    e.preventDefault();
  });

  let queued = false;
  function schedule() { if (queued) return; queued = true; requestAnimationFrame(() => { queued = false; draw(); }); }

  const kinds = new Set(events.filter(e => e.source === 'resmed').map(e => evClass(e.kind)));
  document.querySelectorAll('.legend .lg[data-ev]').forEach(n => { if (!kinds.has(n.dataset.ev)) n.style.display = 'none'; });
  let showEvents = true, showArousals = true;
  const arToggle = document.getElementById('toggle-arousals');
  if (arToggle) arToggle.addEventListener('change', () => {
    showArousals = arToggle.checked;
    host.querySelector('.arlayer')?.classList.toggle('hidden', !showArousals);
  });
  const arCauses = new Set(events.filter(e => e.source === 'arousal').map(e => arCause(e.kind)));
  document.querySelectorAll('.legend [data-ar]').forEach(n => { if (!arCauses.has(n.dataset.ar)) n.style.display = 'none'; });
  const toggle = document.getElementById('toggle-events');
  if (toggle) {
    if (!events.some(e => e.source === 'resmed')) {
      const label = toggle.closest('label');
      if (!d.has_resmed) label.style.display = 'none';  // ring-only night: no CPAP at all
      else {  // CPAP night with zero events: say so instead of hiding the control
        toggle.checked = false; toggle.disabled = true;
        label.classList.add('none');
        label.lastChild.textContent = ' No ResMed events this night';
      }
    }
    toggle.addEventListener('change', () => {
      showEvents = toggle.checked;
      host.querySelector('.evlayer')?.classList.toggle('hidden', !showEvents);
    });
  }
  draw();
  host.nightView = () => ({ ...view, t0, t1 });  // for tests
  // redraw when the chart's width changes (window resize, sidebar, zoom) or the window height (auto height)
  let rt, lastW = main.clientWidth;
  const redraw = () => { clearTimeout(rt); rt = setTimeout(draw, 120); };
  if (window.ResizeObserver) new ResizeObserver(() => { if (main.clientWidth !== lastW) { lastW = main.clientWidth; redraw(); } }).observe(main);
  window.addEventListener('resize', redraw);
}

const AR_LABEL = { respiratory: 'after a CPAP event', desaturation: 'after an O₂ dip',
  movement: 'with movement', spontaneous: 'no obvious cause' };
function arCause(kind) {
  const m = /\(([a-z]+)\)/.exec(kind || '');
  return m && AR_LABEL[m[1]] ? m[1] : 'spontaneous';
}

function evClass(kind) {
  const k = kind.toLowerCase();
  if (k.includes('obstructive')) return 'oa';
  if (k.includes('central')) return 'ca';
  if (k.includes('hypopnea')) return 'h';
  if (k.includes('apnea')) return 'ua';
  return 'other';
}

function renderTrend(host, rows) {
  function draw() {
    host.innerHTML = '';
    const W = Math.max(host.clientWidth, 280), H = 200, L = 34, B = 22, T = 6;
    const svg = el('svg', { viewBox: `0 0 ${W} ${H}`, width: W, height: H }, host);
    const maxMin = Math.max(480, ...rows.map(r => r.s.tib_min || 0));
    const bw = (W - L - 4) / rows.length;
    const y = m => H - B - (m / maxMin) * (H - B - T);
    for (let h = 0; h * 60 <= maxMin; h += 2) {
      el('line', { x1: L, x2: W, y1: y(h * 60), y2: y(h * 60), class: 'grid' }, svg);
      el('text', { x: L - 4, y: y(h * 60) + 3, class: 'axis end' }, svg).textContent = h + 'h';
    }
    rows.forEach((r, i) => {
      let base = 0;
      const w = Math.max(2, Math.min(bw * 0.75, 40)), xx = L + 2 + i * bw + (bw - w) / 2;
      const part = { deep: r.s.deep_min || 0, light: (r.s.nrem_min || 0) - (r.s.deep_min || 0),
        rem: r.s.rem_min || 0, awake: r.s.awake_min || 0 };
      for (const [k, s] of [['deep', 'Deep'], ['light', 'NREM'], ['rem', 'REM'], ['awake', 'Awake']]) {
        const v = part[k];
        const rect = el('rect', { x: xx, y: y(base + v), width: w, height: y(base) - y(base + v), fill: COLORS[s] }, svg);
        el('title', {}, rect).textContent = `${r.d} · ${s === 'NREM' && r.s.deep_min != null ? 'Light NREM' : s} ${Math.round(v)} min`;
        base += v;
      }
      const a = el('a', { href: `/nights/${r.id}` }, svg);
      el('rect', { x: xx, y: T, width: w, height: H - B - T, fill: 'transparent' }, a);
      if (rows.length <= 14 || i % Math.ceil(rows.length / 10) === 0)
        el('text', { x: xx + w / 2, y: H - 6, class: 'axis mid' }, svg).textContent = r.d.slice(5);
    });
  }
  draw();
  let rt; window.addEventListener('resize', () => { clearTimeout(rt); rt = setTimeout(draw, 150); });
}
