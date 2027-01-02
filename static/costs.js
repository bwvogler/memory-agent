// The Costs view: what turns cost and where it went, in the centre pane
// beside Tasks, Skills and Schedules (docs/decisions/0031).
//
// PURE, the way tasks.js, skills.js and schedules.js are and for the same
// reason: no pytest tier executes the served JavaScript, so a browser check
// calls `renderCostsView` directly with hostile input. Nothing here fetches
// or touches history. app.js passes callbacks and view state in `h`:
//
//   h.onChange(patch)       a server-side knob moved: refetch with it
//   h.metric, h.onMetric(m) which measure the chart draws; no refetch
//   h.onOpenChat(id)        open a conversation in the chat pane
//   h.slotFor(group, key)   the colour slot a series keeps across filters
//   h.onClose, h.onRetry, h.icon
//
// All arithmetic is the server's (app/costview.py). This file formats and
// draws. A title, a skill name and a model name are stored text, so:
// `textContent` only, values through `kbFmt`, no class, id or href built from
// a value. A series is coloured by a slot NUMBER this file chooses, never by
// anything in the data.

const COST_RANGES = [['7d', 'Last 7 days'], ['30d', 'Last 30 days'], ['90d', 'Last 90 days'], ['all', 'All time']];
const COST_BUCKETS = [['day', 'By day'], ['week', 'By week']];
const COST_GROUPS = [
  ['kind', 'Kind of turn'], ['model', 'Model'], ['person', 'Person'], ['conversation', 'Chat'],
  ['skill', 'Skill read'], ['outcome', 'How it ended'], ['effort', 'Effort'],
];
const COST_METRICS = [['cost_usd', 'Spend'], ['tokens', 'Tokens'], ['model_rounds', 'Model rounds'], ['turns', 'Turns']];
const COST_FILTERS = [['kind', 'Kind'], ['model', 'Model'], ['person', 'Person'], ['outcome', 'Ended']];
const COST_FILTERABLE = new Set(COST_FILTERS.map(([name]) => name));
const COST_TOKEN_KINDS = [
  ['input_tokens', 'Uncached input'], ['cache_write_tokens', 'Written to cache'],
  ['cache_read_tokens', 'Read from cache'], ['output_tokens', 'Output'],
];
const COST_SLOTS = 8;
const COST_SVG = 'http://www.w3.org/2000/svg';
const COST_MAX_ROWS = 200;

function costMoney(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '-';
  const abs = Math.abs(value);
  if (abs >= 100) return '$' + Math.round(value).toLocaleString('en-US');
  if (abs >= 0.995 || abs === 0) return '$' + value.toFixed(2);
  return '$' + value.toFixed(abs >= 0.0995 ? 2 : 3);
}

function costCount(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '-';
  const abs = Math.abs(value);
  if (abs >= 1e6) return (value / 1e6).toFixed(abs >= 1e7 ? 0 : 1) + 'M';
  if (abs >= 1e4) return Math.round(value / 1e3) + 'k';
  if (abs >= 1e3) return (value / 1e3).toFixed(1) + 'k';
  return String(Math.round(value * 10) / 10);
}

function costShare(value) {
  return typeof value === 'number' && Number.isFinite(value) ? Math.round(value * 100) + '%' : '-';
}

function costMetricText(metric, value) {
  return metric === 'cost_usd' ? costMoney(value) : costCount(value);
}

function costDuration(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '-';
  if (seconds < 90) return Math.round(seconds) + 's';
  return Math.round(seconds / 60) + ' min';
}

function costGap(minutes) {
  if (typeof minutes !== 'number' || !Number.isFinite(minutes)) return '-';
  if (minutes < 90) return Math.max(0, Math.round(minutes)) + ' min';
  if (minutes < 60 * 36) return Math.round(minutes / 60) + ' h';
  return Math.round(minutes / 1440) + ' d';
}

// "+18% on the period before", or nothing when there is nothing to compare.
function costChange(now, before) {
  if (typeof now !== 'number' || typeof before !== 'number' || !(before > 0)) return '';
  const change = (now - before) / before;
  if (Math.abs(change) < 0.005) return 'same as the period before';
  return (change > 0 ? 'up ' : 'down ') + Math.round(Math.abs(change) * 100) + '% on the period before';
}

function costBucketLabel(iso, bucket) {
  const at = new Date(iso + 'T00:00:00Z');
  if (Number.isNaN(at.getTime())) return kbFmt(iso);
  const text = at.toLocaleDateString(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' });
  return bucket === 'week' ? 'week of ' + text : text;
}

function costSvg(tag, attrs) {
  const node = document.createElementNS(COST_SVG, tag);
  Object.entries(attrs || {}).forEach(([name, value]) => node.setAttribute(name, String(value)));
  return node;
}

// A slot is a small integer or 0 for "everything else"; the class is picked
// from that number, never from the series' name.
function costSlotClass(slot) {
  return 'costs-slot-' + (Number.isInteger(slot) && slot >= 1 && slot <= COST_SLOTS ? slot : 0);
}

function costHeader(h) {
  const bar = kbEl('div', 'tasks-bar');
  bar.appendChild(kbEl('h1', 'tasks-title', 'Costs'));
  const close = taskButton('icon-btn tasks-close', '', h.onClose, h.icon && h.icon('close'));
  close.title = 'Close costs';
  close.setAttribute('aria-label', 'Close costs');
  bar.appendChild(close);
  return bar;
}

function costTile(label, value, sub) {
  const tile = kbEl('div', 'costs-tile');
  tile.appendChild(kbEl('span', 'costs-tile-label', label));
  tile.appendChild(kbEl('span', 'costs-tile-value', value));
  if (sub) tile.appendChild(kbEl('span', 'costs-tile-sub', sub));
  return tile;
}

// Two dates, for a period the presets do not offer. Sent on the button, not
// on `change`: a browser fires `change` at each keystroke that leaves a whole
// date, and a refetch then redrew the inputs under the typing. Checked here
// against the bounds the server keeps (app/costview.py), so a pair it would
// refuse is said to be refused and not sent.
const COST_EARLIEST_DAY = '2025-01-01';

function costDates(p, h) {
  const box = kbEl('div', 'costs-dates');
  const row = kbEl('div', 'tasks-selects');
  const custom = p.range === 'custom';
  // Read when asked, not once: a view left open past midnight UTC would
  // otherwise refuse the new day and call yesterday today.
  const utcToday = () => new Date().toISOString().slice(0, 10);
  const inputs = [['From', custom ? p.from : ''], ['To', custom ? p.to : '']].map(([label, value]) => {
    const wrap = kbEl('label', 'tasks-select');
    wrap.appendChild(kbEl('span', 'tasks-select-label', label));
    const input = document.createElement('input');
    input.type = 'date';
    input.min = COST_EARLIEST_DAY;
    input.max = utcToday();
    if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) input.value = value;
    wrap.appendChild(input);
    row.appendChild(wrap);
    return input;
  });
  const problem = kbEl('p', 'task-blocked', '');
  problem.hidden = true;
  problem.setAttribute('role', 'status');
  const apply = () => {
    const [from, to] = inputs.map((input) => input.value);
    const today = utcToday();
    inputs.forEach((input) => { input.max = today; });
    const ok = from && to && from <= to && from >= COST_EARLIEST_DAY && to <= today;
    problem.hidden = Boolean(ok);
    problem.textContent = ok ? '' : 'Pick two dates in order, from 2025 to today. Days are UTC, and today is ' + today + '.';
    // The preset stays in the knobs: it is what shows if the server refuses.
    if (ok) h.onChange({ from, to, bucket: null });
  };
  const go = taskButton('text-btn', 'Show these dates', apply);
  go.type = 'button';
  row.appendChild(go);
  box.appendChild(row);
  box.appendChild(problem);
  return box;
}

function costControls(data, h) {
  const p = data.params || {};
  const filters = p.filters || {};
  const tools = kbEl('div', 'tasks-tools');
  const row = kbEl('div', 'tasks-selects');
  const range = p.range === 'custom' ? [['custom', kbFmt(p.from) + ' to ' + kbFmt(p.to)], ...COST_RANGES] : COST_RANGES;
  row.appendChild(taskSelect('Period', p.range, range, (value) => { if (value !== 'custom') h.onChange({ range: value, bucket: null, from: null, to: null }); }));
  row.appendChild(taskSelect('Bars', p.bucket, COST_BUCKETS, (value) => h.onChange({ bucket: value })));
  row.appendChild(taskSelect('Split by', p.group, COST_GROUPS, (value) => h.onChange({ group: value })));
  row.appendChild(taskSelect('Measure', h.metric, COST_METRICS, (value) => h.onMetric(value)));
  tools.appendChild(row);
  tools.appendChild(costDates(p, h));
  const narrow = kbEl('div', 'tasks-selects');
  COST_FILTERS.forEach(([name, label]) => {
    const choices = Array.isArray(data.choices && data.choices[name]) ? data.choices[name] : [];
    const picked = Array.isArray(filters[name]) && filters[name].length ? filters[name][0] : '';
    const options = [['', 'All']];
    choices.slice(0, COST_MAX_ROWS).forEach((choice) => {
      options.push([String(choice.value), kbFmt(choice.label) + ' (' + costCount(choice.turns) + ')']);
    });
    // A filter kept from an earlier visit may name a value this range lacks.
    if (picked && !options.some(([value]) => value === picked)) options.push([picked, kbFmt(picked) + ' (0)']);
    narrow.appendChild(taskSelect(label, picked, options, (value) => h.onChange({ [name]: value || null })));
  });
  tools.appendChild(narrow);
  return tools;
}

// What the filters hide: never quieter than the figures they change.
function costShown(data, h) {
  const box = kbEl('div', 'tasks-summary');
  const filtered = data.shown !== data.total;
  box.appendChild(kbEl('p', 'tasks-count', filtered
    ? costCount(data.shown) + ' of ' + costCount(data.total) + ' turns in this period match the filters'
    : costCount(data.total) + ' turns in this period'));
  if (filtered) {
    const line = kbEl('p', 'tasks-hidden-item');
    line.appendChild(kbEl('span', '', costCount(data.total - data.shown) + ' are left out of every figure below.'));
    line.appendChild(taskButton('text-btn', 'Show all', () => h.onChange({ kind: null, model: null, person: null, outcome: null })));
    box.appendChild(line);
  }
  if (data.truncated) {
    box.appendChild(kbEl('p', 'task-blocked', 'This period holds more turns than one view reads. The earliest are missing: pick a shorter period.'));
  }
  return box;
}

function costTiles(data) {
  const s = data.summary || {};
  const before = data.previous;
  const tiles = kbEl('div', 'costs-tiles');
  // A comparison with a period whose turns were not all costed would read a
  // gap in the ledger as a rise in spend.
  const beforeUncosted = before ? (before.turns || 0) - (before.costed || 0) : 0;
  const spendChange = !before ? ''
    : beforeUncosted > 0 ? 'the period before has ' + (beforeUncosted === 1 ? 'a turn' : costCount(beforeUncosted) + ' turns') + ' with no cost recorded'
      : costChange(s.cost_usd, before.cost_usd);
  tiles.appendChild(costTile('Spend', costMoney(s.cost_usd), spendChange));
  const uncosted = (s.turns || 0) - (s.costed || 0);
  tiles.appendChild(costTile('Turns', costCount(s.turns),
    uncosted > 0 ? uncosted + ' with no cost recorded' : (before ? costChange(s.turns, before.turns) : '')));
  tiles.appendChild(costTile('Typical turn', costMoney(s.median_cost_usd), 'nine in ten under ' + costMoney(s.p90_cost_usd)));
  tiles.appendChild(costTile('Read from cache', costShare(s.cache_hit_share), 'of all prompt tokens'));
  tiles.appendChild(costTile('Did not end well', costCount(s.failed), 'reverted, flagged, stopped or failed'));
  return tiles;
}

// One stacked bar per bucket. `series` is [{label, slot, values: [n...]}];
// every bucket lists every series in one tooltip, and a bucket is reachable
// by keyboard. The same numbers are in the table under the chart.
function costChart(title, buckets, bucket, series, metric, legendClick) {
  const fig = kbEl('figure', 'costs-chart');
  fig.appendChild(kbEl('figcaption', 'costs-chart-title', title));
  const totals = buckets.map((_, i) => series.reduce((sum, s) => sum + (s.values[i] || 0), 0));
  const top = Math.max(0, ...totals);
  if (!buckets.length || !(top > 0)) {
    fig.appendChild(kbEl('div', 'kbview-blank', 'Nothing to draw in this period.'));
    return fig;
  }
  // Drawn at the size it will be shown, so the axis text stays readable on
  // a phone, where a wide drawing scaled down would shrink it by half.
  const narrow = typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(max-width: 600px)').matches;
  const W = narrow ? 360 : 720; const H = narrow ? 200 : 220; const left = 48; const right = 8; const topPad = 10; const bottom = 24;
  const plotW = W - left - right; const plotH = H - topPad - bottom;
  const step = plotW / buckets.length;
  const barW = Math.max(2, Math.min(28, step - 2));
  const wrap = kbEl('div', 'costs-plot');
  const svg = costSvg('svg', { viewBox: '0 0 ' + W + ' ' + H, role: 'img', class: 'costs-svg' });
  svg.setAttribute('aria-label', title);
  [0, 0.5, 1].forEach((share) => {
    const y = topPad + plotH * (1 - share);
    svg.appendChild(costSvg('line', { x1: left, x2: W - right, y1: y, y2: y, class: share ? 'costs-grid' : 'costs-axis' }));
    const tick = costSvg('text', { x: left - 6, y: y + 4, 'text-anchor': 'end', class: 'costs-tick' });
    tick.textContent = costMetricText(metric, top * share);
    svg.appendChild(tick);
  });
  const labelled = new Set([0, Math.floor((buckets.length - 1) / 2), buckets.length - 1]);
  const tip = kbEl('div', 'costs-tip');
  tip.hidden = true;
  const showTip = (i, column) => {
    tip.textContent = '';
    tip.appendChild(kbEl('div', 'costs-tip-head', costBucketLabel(buckets[i], bucket)));
    series.forEach((s) => {
      if (!s.values[i]) return;
      const line = kbEl('div', 'costs-tip-row');
      line.appendChild(kbEl('span', 'costs-key ' + costSlotClass(s.slot)));
      line.appendChild(kbEl('strong', '', costMetricText(metric, s.values[i])));
      line.appendChild(kbEl('span', '', kbFmt(s.label)));
      tip.appendChild(line);
    });
    if (series.length > 1) {
      const sum = kbEl('div', 'costs-tip-row');
      sum.appendChild(kbEl('span', 'costs-key'));
      sum.appendChild(kbEl('strong', '', costMetricText(metric, totals[i])));
      sum.appendChild(kbEl('span', '', 'in all'));
      tip.appendChild(sum);
    }
    tip.hidden = false;
    const share = (left + step * (i + 0.5)) / W;
    tip.style.left = (share * 100) + '%';
    tip.classList.toggle('is-right', share > 0.6);
    svg.querySelectorAll('.costs-col.is-on').forEach((node) => node.classList.remove('is-on'));
    column.classList.add('is-on');
  };
  const hideTip = () => {
    tip.hidden = true;
    svg.querySelectorAll('.costs-col.is-on').forEach((node) => node.classList.remove('is-on'));
  };
  buckets.forEach((iso, i) => {
    const x = left + step * i + (step - barW) / 2;
    const column = costSvg('g', { class: 'costs-col', tabindex: 0, role: 'img' });
    column.setAttribute('aria-label', costBucketLabel(iso, bucket) + ': ' + costMetricText(metric, totals[i]));
    let y = topPad + plotH;
    const drawn = series.filter((s) => s.values[i] > 0);
    drawn.forEach((s, at) => {
      const full = (s.values[i] / top) * plotH;
      // A 2px gap of the surface between stacked segments.
      const h = Math.max(1, full - (at < drawn.length - 1 ? 2 : 0));
      y -= full;
      const last = at === drawn.length - 1;
      const r = last ? Math.min(4, barW / 2, h) : 0;
      const d = 'M' + x + ',' + (y + h) + ' V' + (y + r) + ' Q' + x + ',' + y + ' ' + (x + r) + ',' + y
        + ' H' + (x + barW - r) + ' Q' + (x + barW) + ',' + y + ' ' + (x + barW) + ',' + (y + r) + ' V' + (y + h) + ' Z';
      column.appendChild(costSvg('path', { d, class: 'costs-seg ' + costSlotClass(s.slot) }));
    });
    // The hit area is the whole column, not the painted part of it.
    column.appendChild(costSvg('rect', { x: left + step * i, y: topPad, width: step, height: plotH, class: 'costs-hit' }));
    column.addEventListener('pointerenter', () => showTip(i, column));
    column.addEventListener('pointerleave', hideTip);
    column.addEventListener('focus', () => showTip(i, column));
    column.addEventListener('blur', hideTip);
    svg.appendChild(column);
    if (labelled.has(i)) {
      const anchor = i === 0 ? 'start' : (i === buckets.length - 1 && i > 0 ? 'end' : 'middle');
      const lx = i === 0 ? left : (anchor === 'end' ? W - right : left + step * (i + 0.5));
      const label = costSvg('text', { x: lx, y: H - 6, 'text-anchor': anchor, class: 'costs-tick' });
      label.textContent = costBucketLabel(iso, 'day');
      svg.appendChild(label);
    }
  });
  wrap.appendChild(svg);
  wrap.appendChild(tip);
  fig.appendChild(wrap);
  if (series.length > 1) {
    const legend = kbEl('div', 'costs-legend');
    series.forEach((s) => {
      const clickable = legendClick && s.key !== undefined && s.key !== null;
      const item = clickable ? taskButton('costs-legend-item is-button', '', () => legendClick(s.key)) : kbEl('span', 'costs-legend-item');
      item.appendChild(kbEl('span', 'costs-swatch ' + costSlotClass(s.slot)));
      item.appendChild(kbEl('span', '', kbFmt(s.label)));
      if (clickable) item.title = 'Show only this';
      legend.appendChild(item);
    });
    fig.appendChild(legend);
  }
  return fig;
}

function costSpendChart(data, h) {
  const p = data.params || {};
  const s = data.series || {};
  const buckets = Array.isArray(s.buckets) ? s.buckets : [];
  const metric = COST_METRICS.some(([name]) => name === h.metric) ? h.metric : 'cost_usd';
  const metricName = COST_METRICS.find(([name]) => name === metric)[1];
  const groupName = (COST_GROUPS.find(([name]) => name === p.group) || ['', 'group'])[1].toLowerCase();
  const pick = (points) => (Array.isArray(points) ? points : []).map((point) => (point && typeof point[metric] === 'number' ? point[metric] : 0));
  // A turn stands whole under each model it used, so turns and rounds cannot
  // be stacked by model, though its money and tokens divide exactly.
  const wholeTurns = (metric === 'turns' || metric === 'model_rounds') && s.additive_counts === false;
  if (s.additive === false || wholeTurns) {
    const fig = costChart(metricName + ' over time', buckets, p.bucket, [{ label: 'All turns', slot: 1, values: pick(s.total) }], metric, null);
    fig.appendChild(kbEl('p', 'costs-note', s.additive === false
      ? 'A turn that read several skills is counted under each of them, so the bars are not split by skill. The table below has each skill.'
      : 'A turn that used several models is counted under each of them, so these bars are not split by model. Spend and tokens are.'));
    return fig;
  }
  const groups = Array.isArray(s.groups) ? s.groups : [];
  const series = groups.map((g) => ({
    key: g.key === 'other' ? null : g.key,
    label: g.label,
    slot: g.key === 'other' ? 0 : h.slotFor(p.group, String(g.key)),
    values: pick(g.points),
  }));
  const canFilter = COST_FILTERABLE.has(p.group);
  return costChart(metricName + ' over time, by ' + groupName, buckets, p.bucket, series, metric,
    canFilter ? (key) => h.onChange({ [p.group]: key }) : null);
}

function costTokenChart(data) {
  const p = data.params || {};
  const s = data.series || {};
  const buckets = Array.isArray(s.buckets) ? s.buckets : [];
  const tokens = Array.isArray(s.tokens) ? s.tokens : [];
  const series = COST_TOKEN_KINDS.map(([key, label], at) => ({
    label, slot: at + 1, values: tokens.map((t) => (t && typeof t[key] === 'number' ? t[key] : 0)),
  }));
  const fig = costChart('Tokens over time, by what they were', buckets, p.bucket, series, 'tokens', null);
  fig.appendChild(kbEl('p', 'costs-note', 'A token read from cache costs about a tenth of an uncached one; one written to cache costs up to twice as much; an output token about five times.'));
  return fig;
}

// A table whose header cells sort it. `columns` is [{label, text(row),
// value(row), num}]; `onRow` makes a row open something.
function costTable(columns, rows, opts) {
  const o = opts || {};
  const table = kbEl('table', 'kbview-table costs-table');
  const head = document.createElement('tr');
  const body = document.createElement('tbody');
  let sorted = { at: -1, down: true };
  const paint = () => {
    const shown = rows.slice();
    if (sorted.at >= 0) {
      const value = columns[sorted.at].value;
      shown.sort((a, b) => {
        const x = value(a); const y = value(b);
        const order = (typeof x === 'number' && typeof y === 'number') ? x - y
          : (x === null || x === undefined) ? -1 : (y === null || y === undefined) ? 1 : String(x).localeCompare(String(y));
        return sorted.down ? -order : order;
      });
    }
    body.textContent = '';
    shown.slice(0, COST_MAX_ROWS).forEach((row) => {
      const tr = document.createElement('tr');
      columns.forEach((column) => {
        const td = kbEl('td', column.num ? 'costs-num' : '', column.text(row));
        tr.appendChild(td);
      });
      if (o.onRow && o.onRow(row)) {
        tr.classList.add('kbview-opens');
        tr.tabIndex = 0;
        const open = o.onRow(row);
        tr.addEventListener('click', open);
        tr.addEventListener('keydown', (e) => { if (e.key === 'Enter') open(); });
      }
      body.appendChild(tr);
    });
  };
  columns.forEach((column, at) => {
    const th = kbEl('th', column.num ? 'costs-num' : '');
    const btn = taskButton('costs-sort', column.label, () => {
      sorted = { at, down: sorted.at === at ? !sorted.down : true };
      head.querySelectorAll('th').forEach((cell) => cell.removeAttribute('aria-sort'));
      th.setAttribute('aria-sort', sorted.down ? 'descending' : 'ascending');
      paint();
    });
    th.appendChild(btn);
    head.appendChild(th);
  });
  const thead = document.createElement('thead');
  thead.appendChild(head);
  table.appendChild(thead);
  table.appendChild(body);
  paint();
  const scroll = kbEl('div', 'costs-scroll');
  scroll.appendChild(table);
  if (rows.length > COST_MAX_ROWS) scroll.appendChild(kbEl('p', 'costs-note', 'Showing ' + COST_MAX_ROWS + ' of ' + rows.length + ' rows.'));
  return scroll;
}

function costBreakdown(data, h) {
  const p = data.params || {};
  const rows = Array.isArray(data.breakdown) ? data.breakdown : [];
  const section = kbEl('section', 'costs-section');
  const name = (COST_GROUPS.find(([group]) => group === p.group) || ['', 'Group'])[1];
  section.appendChild(kbEl('h2', '', 'By ' + name.toLowerCase()));
  if (!rows.length) { section.appendChild(kbEl('div', 'kbview-blank', 'No turns in this period.')); return section; }
  const columns = [
    { label: name, text: (r) => kbFmt(r.label), value: (r) => String(r.label) },
    { label: 'Spend', num: true, text: (r) => costMoney(r.cost_usd), value: (r) => r.cost_usd },
    { label: 'Turns', num: true, text: (r) => costCount(r.turns) + (r.costed < r.turns ? ' (' + r.costed + ' costed)' : ''), value: (r) => r.turns },
    { label: 'Typical', num: true, text: (r) => costMoney(r.median_cost_usd), value: (r) => r.median_cost_usd },
    { label: '9 in 10 under', num: true, text: (r) => costMoney(r.p90_cost_usd), value: (r) => r.p90_cost_usd },
    { label: 'Rounds a turn', num: true, text: (r) => costCount(r.rounds_per_turn), value: (r) => r.rounds_per_turn },
    { label: 'From cache', num: true, text: (r) => costShare(r.cache_hit_share), value: (r) => r.cache_hit_share },
    { label: 'Ended badly', num: true, text: (r) => costCount(r.failed), value: (r) => r.failed },
  ];
  section.appendChild(costTable(columns, rows, {
    onRow: (r) => {
      if (COST_FILTERABLE.has(p.group)) return () => h.onChange({ [p.group]: String(r.key) });
      if (p.group === 'conversation' && r.key !== 'none') return () => h.onOpenChat(String(r.key));
      return null;
    },
  }));
  if (p.group === 'model') section.appendChild(kbEl('p', 'costs-note', 'A turn that used two models is a turn in both rows; its money and tokens are divided between them exactly.'));
  return section;
}

function costTurnColumns() {
  return [
    { label: 'When', text: (t) => taskDate(t.at), value: (t) => Date.parse(t.at) },
    { label: 'Cost', num: true, text: (t) => costMoney(t.cost_usd), value: (t) => t.cost_usd },
    { label: 'Kind', text: (t) => kbFmt(t.kind), value: (t) => String(t.kind) },
    { label: 'Chat', text: (t) => (t.conversation_id ? (kbFmt(t.title) || 'untitled') : '-'), value: (t) => String(t.title || '') },
    { label: 'Who', text: (t) => kbFmt(t.person) || '-', value: (t) => String(t.person || '') },
    { label: 'Ended', text: (t) => kbFmt(t.outcome), value: (t) => String(t.outcome) },
    { label: 'Rounds', num: true, text: (t) => costCount(t.model_rounds), value: (t) => t.model_rounds },
    { label: 'Took', num: true, text: (t) => costDuration(t.seconds), value: (t) => t.seconds },
    { label: 'Since last', num: true, text: (t) => costGap(t.minutes_since_last), value: (t) => t.minutes_since_last },
    { label: 'From cache', num: true, text: (t) => costShare(t.cache_hit_share), value: (t) => t.cache_hit_share },
    { label: 'Written', num: true, text: (t) => costCount(t.tokens && t.tokens.cache_write_tokens), value: (t) => t.tokens && t.tokens.cache_write_tokens },
    { label: 'Output', num: true, text: (t) => costCount(t.tokens && t.tokens.output_tokens), value: (t) => t.tokens && t.tokens.output_tokens },
    { label: 'Models', text: (t) => Object.keys(t.models || {}).map(kbFmt).join(', ') || '-', value: (t) => Object.keys(t.models || {}).join(',') },
  ];
}

function costTurns(turns, h) {
  return costTable(costTurnColumns(), turns, {
    onRow: (t) => (t.conversation_id ? () => h.onOpenChat(String(t.conversation_id)) : null),
  });
}

function costTopTurns(data, h) {
  const section = kbEl('section', 'costs-section');
  section.appendChild(kbEl('h2', '', 'Most expensive turns'));
  const turns = Array.isArray(data.turns) ? data.turns : [];
  if (!turns.length) { section.appendChild(kbEl('div', 'kbview-blank', 'No turns in this period.')); return section; }
  section.appendChild(kbEl('p', 'costs-note', 'A row in a chat opens that chat.'));
  section.appendChild(costTurns(turns, h));
  return section;
}

function costChecks(data, h) {
  const section = kbEl('section', 'costs-section');
  section.appendChild(kbEl('h2', '', 'Where to look'));
  section.appendChild(kbEl('p', 'costs-note', 'Each is counted over the turns shown above. A check that found nothing still says so.'));
  (Array.isArray(data.checks) ? data.checks : []).forEach((check) => {
    const found = check.count > 0;
    const box = kbEl('details', 'costs-check' + (found ? '' : ' is-clear'));
    const summary = kbEl('summary', 'costs-check-head');
    summary.appendChild(kbEl('span', 'costs-check-title', kbFmt(check.title)));
    summary.appendChild(kbEl('span', 'costs-check-count', found
      ? costCount(check.count) + (check.count === 1 ? ' turn, ' : ' turns, ') + costMoney(check.cost_usd)
      : 'none'));
    box.appendChild(summary);
    box.appendChild(kbEl('p', 'costs-note', kbFmt(check.why)));
    if (check.note) box.appendChild(kbEl('p', 'costs-note', kbFmt(check.note)));
    const turns = Array.isArray(check.turns) ? check.turns : [];
    if (turns.length) {
      if (check.count > turns.length) box.appendChild(kbEl('p', 'costs-note', 'The ' + turns.length + ' that cost most:'));
      box.appendChild(costTurns(turns, h));
    }
    section.appendChild(box);
  });
  return section;
}

// Turns people took in other Claude apps, logged here (docs/decisions/0033).
// A count and never a price: nothing reports one, and an estimate from the
// visible text would leave out most of what a turn is made of.
const COST_SOURCES = new Map([['claude.ai', 'claude.ai'], ['claude-code', 'Claude Code'], ['claude', 'Claude']]);

function costTally(rows) {
  return rows.map((row) => kbFmt(row.value) + (rows.length > 1 ? ' (' + costCount(row.turns) + ')' : '')).join(', ');
}

function costOutside(data) {
  if (Array.isArray(data.outside) && !data.outside.length) return null;
  const section = kbEl('section', 'costs-section');
  section.appendChild(kbEl('h2', '', 'In other Claude apps'));
  if (!Array.isArray(data.outside)) {
    section.appendChild(kbEl('div', 'kbview-warning', 'These turns could not be read.'));
    return section;
  }
  section.appendChild(kbEl('p', 'costs-note',
    'Turns logged from elsewhere in this period, in none of the figures above. Their cost is not reported, so it is not shown. The filters do not apply.'));
  if (data.outside_truncated) section.appendChild(kbEl('div', 'kbview-warning', 'There are more than could be counted.'));
  const tiles = kbEl('div', 'costs-tiles');
  for (const group of data.outside) {
    const name = COST_SOURCES.get(group.source) || kbFmt(group.source);
    const sub = [
      costCount(group.chats) + (group.chats === 1 ? ' chat' : ' chats'),
      'Model: ' + costTally(group.models),
      'Effort: ' + costTally(group.efforts),
    ];
    if (group.unanswered) sub.push(costCount(group.unanswered) + ' with no reply logged');
    tiles.appendChild(costTile(group.account ? name + ' · ' + kbFmt(group.account) : name,
      costCount(group.turns) + (group.turns === 1 ? ' turn' : ' turns'), sub.join('. ') + '.'));
  }
  section.appendChild(tiles);
  return section;
}

function costExtras(data) {
  const section = kbEl('section', 'costs-section');
  section.appendChild(kbEl('h2', '', 'Not counted above'));
  section.appendChild(kbEl('p', 'costs-note', 'Model calls that are not turns. All time, in tokens: nothing reports their price.'));
  const side = data.side_calls;
  const jev = data.decisions;
  if (!Array.isArray(side) || !Array.isArray(jev)) {
    section.appendChild(kbEl('div', 'kbview-warning', 'These figures could not be read.'));
    return section;
  }
  const add = (rows, key) => rows.reduce((sum, row) => sum + (typeof row[key] === 'number' ? row[key] : 0), 0);
  const tiles = kbEl('div', 'costs-tiles');
  tiles.appendChild(costTile('Chat titles', costCount(add(side, 'calls')) + ' calls',
    costCount(add(side, 'input_tokens') + add(side, 'output_tokens')) + ' tokens'));
  tiles.appendChild(costTile('Advisory decisions', costCount(add(jev, 'decisions')) + ' asked',
    costCount(add(jev, 'input_tokens')) + ' tokens, ' + costCount(add(jev, 'acted')) + ' acted on'));
  section.appendChild(tiles);
  return section;
}

function renderCostsView(data, container, h) {
  const root = kbEl('div', 'tasks costs');
  root.appendChild(costHeader(h));
  root.appendChild(kbEl('p', 'tasks-sub', 'What the agent\'s turns cost, as the model reported it. Times are UTC.'));
  root.appendChild(costControls(data, h));
  root.appendChild(costShown(data, h));
  root.appendChild(costTiles(data));
  root.appendChild(costSpendChart(data, h));
  root.appendChild(costTokenChart(data));
  root.appendChild(costBreakdown(data, h));
  root.appendChild(costTopTurns(data, h));
  root.appendChild(costChecks(data, h));
  const elsewhere = costOutside(data);
  if (elsewhere) root.appendChild(elsewhere);
  root.appendChild(costExtras(data));
  container.textContent = '';
  container.appendChild(root);
}

function renderCostsError(container, message, h) {
  const root = kbEl('div', 'tasks costs');
  root.appendChild(costHeader(h));
  const box = kbEl('div', 'kbview-warning');
  box.appendChild(kbEl('strong', '', 'The cost ledger could not be read.'));
  box.appendChild(kbEl('span', '', kbFmt(message) || 'Unknown error.'));
  root.appendChild(box);
  if (h.onRetry) root.appendChild(taskButton('filled-btn', 'Try again', h.onRetry));
  container.textContent = '';
  container.appendChild(root);
}
