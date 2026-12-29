'use strict';
// etfpulse 界面：每 3 秒拉一次 /api/state，图表数据按需拉取。

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const num = v => typeof v === 'number' && isFinite(v);
const fix = (v, d = 2) => num(v) ? v.toFixed(d) : '—';
const priceText = (v, etf) => num(v) ? v.toFixed(etf ? 3 : 2) : '—';
const pct = r => num(r.price) && num(r.prev) && r.prev > 0 ? (r.price / r.prev - 1) * 100 : null;
const tone = v => v > 0 ? 'up' : v < 0 ? 'down' : '';
const cash = v => !num(v) ? '—' : v >= 1e8 ? (v / 1e8).toFixed(2) + ' 亿' : (v / 1e4).toFixed(0) + ' 万';
const hhmm = s => (s || '').slice(11, 16);

let state = null, tab = 'team', selected = '', period = 'day', filter = 'all', eventDay = '';
let flags = {ma: true, macd: true, rsi: false, pen: false};
let barsCache = {}, intradayCache = {}, openEvents = new Set(), lastSig = '';

async function api(path, body) {
  const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Etfpulse': '1'}, body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
function toast(msg) {
  const t = $('#toast'); t.textContent = msg; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { t.hidden = true; }, 2600);
}

// ---------------- 轮询与总渲染 ----------------
async function poll() {
  if (document.hidden) return;
  try {
    state = await api('/api/state');
  } catch (e) {
    $('#status').innerHTML = '<span class="err">未连接到本机程序，请确认 etfpulse 仍在运行</span>';
    return;
  }
  const sig = JSON.stringify([state.updated, state.error, state.notify, state.indices, state.etfs, state.team, state.watch, state.push, state.events.length, state.loading]);
  renderStatus();
  if (sig === lastSig) return;
  lastSig = sig;
  render();
}
function renderStatus() {
  const s = state;
  let html = s.active ? '<span class="live">● 盘中</span> ' : '休市 ';
  html += s.updated ? '更新于北京时间 ' + esc(s.updated.slice(11)) : '正在加载…';
  if (new Date().getTimezoneOffset() !== -480) html += '（本地 ' + new Date(s.updated ? s.updated.replace(' ', 'T') + '+08:00' : Date.now()).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false}) + '）';
  if (s.loading) html += ' · 首次加载历史数据中';
  if (s.error) html += ' · <span class="err">' + esc(s.error) + '</span>';
  if (s.watch.error) html += ' · <span class="err">' + esc(s.watch.error) + '</span>';
  if (s.push.feishu) html += s.push.error ? ' · <span class="err">飞书推送失败：' + esc(s.push.error) + '</span>' : ' · 飞书已配置';
  $('.actions').hidden = !!s.readonly;
  $('#status').innerHTML = html;
  $('#notify').checked = !!s.notify;
  const n = s.events.filter(e => e.alert).length;
  $('#count').textContent = n ? String(n) : '';
}
function render() {
  if (!state) return;
  if (tab === 'team') renderTeam();
  if (tab === 'watch') renderWatch();
  if (tab === 'index') { renderIndex(); if (selected) renderDetail(); }
  if (tab === 'etf') renderEtf();
  if (tab === 'events') renderEvents();
}

// ---------------- 国家队 ----------------
const yi = (v, d = 1) => !num(v) ? '—' : (v > 0 ? '+' : v < 0 ? '−' : '') + (Math.abs(v) / 1e8).toFixed(d);
function renderTeam() {
  const t = state.team, days = t.days || [], last = days[0];
  const box = (title, value, cls, sub) => '<div class="card"><span class="muted">' + title + '</span><b class="' + cls + '">' + value + '</b><span class="muted">' + sub + '</span></div>';
  const way = t.total < t.levels[0] * 1e8 ? '未到提醒档位' : t.way > 0 ? '疑似买入' : t.way < 0 ? '疑似卖出' : '方向不明';
  const next = t.levels.find(x => t.total < x * 1e8);
  $('#teamNow').innerHTML =
    box('今天盘中累计放量（疑似）', (t.total / 1e8).toFixed(1) + ' 亿', t.total < t.levels[0] * 1e8 ? '' : tone(t.way), way + (t.last ? ' · 截至 ' + esc(t.last) : '') + (next ? ' · 下一档 ' + next + ' 亿' : '')) +
    box(last ? esc(last.date) + (last.complete ? ' 净申赎（已确认）' : ' 净申赎（未公布完）') : '净申赎（已确认）', last ? yi(last.net) + ' 亿' : '—', last ? tone(last.net) : '', last ? (last.net >= 0 ? '净申购，偏买入' : '净赎回，偏卖出') + (last.missing.length ? ' · 缺 ' + last.missing.length + ' 只' : '') : '等待交易所数据') +
    box('近 3 个已确认交易日合计', num(t.trend) ? yi(t.trend) + ' 亿' : '—', tone(t.trend), '盘中方向的参照');
  if (!days.length) { $('#teamTable').innerHTML = '<tbody><tr><td class="muted">正在下载份额数据…</td></tr></tbody>'; return; }
  const cell = v => '<td class="' + (num(v) && Math.abs(v) >= 1e7 ? tone(v) : 'muted') + '">' + (num(v) ? yi(v) : '—') + '</td>';
  const sum = c => days.reduce((a, d) => a + (d.funds[c] || 0), 0);
  const rows = state.etfs.map(e => ({e: e, sum: sum(e.code)})).sort((a, b) => Math.abs(b.sum) - Math.abs(a.sum));
  $('#teamTable').innerHTML = '<thead><tr><th>ETF</th><th>今天盘中放量</th>' + days.map(d => '<th>' + esc(d.date.slice(5)) + (d.complete ? '' : '*') + '</th>').join('') + '<th>合计</th></tr></thead><tbody>' +
    '<tr class="total"><td>合计</td><td>' + (t.total / 1e8).toFixed(1) + '</td>' + days.map(d => cell(d.net)).join('') + cell(days.reduce((a, d) => a + d.net, 0)) + '</tr>' +
    rows.map(r => '<tr><td>' + esc(r.e.name) + '<span class="code">' + esc(r.e.code) + '</span></td><td class="muted">' + (t.funds[r.e.code] ? (t.funds[r.e.code][0] / 1e8).toFixed(1) : '—') + '</td>' +
      days.map(d => cell(d.funds[r.e.code])).join('') + cell(r.sum) + '</tr>').join('') + '</tbody>';
}

// ---------------- 自选 ----------------
function atrGauge(v, steps) {
  if (!num(v)) return '<span class="muted">—</span>';
  const max = steps[1], x = k => 50 + Math.max(-1, Math.min(1, k / max)) * 50, a = Math.min(50, x(v)), b = Math.max(50, x(v));
  return '<span class="gauge" title="刻度：±' + steps[0] + ' 倍 ATR"><i class="' + tone(v) + '" style="left:' + a.toFixed(1) + '%;width:' + (b - a).toFixed(1) + '%"></i>' +
    '<u style="left:' + x(-steps[0]) + '%"></u><u style="left:50%"></u><u style="left:' + x(steps[0]) + '%"></u></span> <span class="' + (Math.abs(v) >= steps[0] ? tone(v) : 'muted') + '">' + (v > 0 ? '+' : '') + v.toFixed(1) + '</span>';
}
function sparkline(ys, prev) {
  if (!ys || ys.length < 2) return '<span class="muted">—</span>';
  const lo = Math.min(prev, ...ys), hi = Math.max(prev, ...ys), y = v => 25 - 22 * (v - lo) / (hi - lo || 1);
  return '<svg class="spark" viewBox="0 0 110 28" role="img" aria-label="今日走势"><line x1="0" x2="110" y1="' + y(prev) + '" y2="' + y(prev) + '"/><path class="' + tone(ys[ys.length - 1] - prev) + '" d="' +
    ys.map((v, i) => (i ? 'L' : 'M') + (110 * i / (ys.length - 1)).toFixed(1) + ' ' + y(v).toFixed(1)).join('') + '"/></svg>';
}
function renderWatch() {
  const w = state.watch;
  if (!w.rows.length) { $('#watchTable').innerHTML = '<tbody><tr><td class="muted">自选是空的。在运行 etfpulse 的机器上添加：python3 -m etfpulse watch add 601857 00700.HK AAPL</td></tr></tbody>'; return; }
  const head = '<thead><tr><th>自选</th><th>现价</th><th>涨跌幅</th><th>今日走势</th><th>波动（ATR 倍数）</th><th>量比</th><th>20 日区间</th><th>设定价位</th><th>提醒</th><th>更新</th><th>状态</th></tr></thead>';
  $('#watchTable').innerHTML = head + '<tbody>' + w.rows.map(r => {
    const c = pct(r), etf = r.type === 'ETF';
    const set = r.above.map(x => '<span class="up">↑' + x + '</span>').concat(r.below.map(x => '<span class="down">↓' + x + '</span>')).join(' ');
    return '<tr><td>' + esc(r.name) + '<span class="code">' + esc(r.code) + '</span></td><td class="' + tone(c) + '">' + priceText(r.price, etf) + '</td>' +
      '<td class="' + tone(c) + '">' + (c == null ? '—' : (c > 0 ? '+' : '') + c.toFixed(2) + '%') + '</td><td>' + sparkline(r.spark, r.prev) + '</td><td>' + atrGauge(r.move, w.steps) + '</td>' +
      '<td class="' + (r.ratio >= 2 ? 'warm' : '') + '">' + fix(r.ratio) + '</td>' +
      '<td>' + (num(r.low) ? position({price: r.price, support: [r.low], pressure: [0, r.high]}).replace(/title="[^"]*"/, 'title="前 20 日最低 ' + priceText(r.low, etf) + ' → 最高 ' + priceText(r.high, etf) + '"') : '—') + '</td>' +
      '<td>' + (set || '<span class="muted">—</span>') + '</td><td class="muted">' + (r.alerts === 'all' ? '全部' : '价位、涨跌停') + '</td><td class="muted">' + esc(r.time || '—') + '</td><td>' + stateTag(r) + '</td></tr>';
  }).join('') + '</tbody>';
}

// ---------------- 指数表 ----------------
function stateTag(r) {
  const c = r.state === '实时' ? 'live' : r.state === '延迟' ? 'late' : '';
  return '<span class="tag ' + c + '">' + esc(r.state || '') + '</span>';
}
function position(r) {
  if (!num(r.price) || !r.support || !r.pressure) return '';
  const lo = r.support[0], hi = r.pressure[1];
  const p = Math.max(0, Math.min(1, (r.price - lo) / (hi - lo || 1)));
  return '<span class="pos" title="支撑区下沿 → 压力区上沿"><i style="left:calc(' + (p * 100).toFixed(1) + '% - 2px)"></i></span>';
}
function zone(z) { return z ? fix(z[0]) + '–' + fix(z[1]) : '—'; }
function renderIndex() {
  const head = '<thead><tr><th>指数</th><th>现价</th><th>涨跌幅</th><th>状态</th><th>支撑区</th><th>压力区</th><th>位置</th><th>MA20</th><th>MA60</th><th>量比</th></tr></thead>';
  const body = state.indices.map(r => {
    const c = pct(r);
    const warn = r.warning ? ' <span class="tag late" title="' + esc(r.warning) + '">!</span>' : '';
    return '<tr class="click' + (r.code === selected ? ' sel' : '') + '" tabindex="0" data-code="' + esc(r.code) + '">' +
      '<td>' + esc(r.name) + '<span class="code">' + esc(r.code) + '</span>' + warn + '</td>' +
      '<td class="' + tone(c) + '">' + priceText(r.price) + '</td>' +
      '<td class="' + tone(c) + '">' + (c == null ? '—' : (c > 0 ? '+' : '') + c.toFixed(2) + '%') + '</td>' +
      '<td>' + stateTag(r) + '</td><td>' + zone(r.support) + '</td><td>' + zone(r.pressure) + '</td>' +
      '<td>' + position(r) + '</td><td>' + fix(r.ma20) + '</td><td>' + fix(r.ma60) + '</td>' +
      '<td>' + fix(r.volumeRatio) + '</td></tr>';
  }).join('');
  $('#indexTable').innerHTML = head + '<tbody>' + body + '</tbody>';
}

// ---------------- ETF 表 ----------------
function ratioCell(v, n, k) {
  if (!num(v)) return '<td class="muted">—</td>';
  const c = v >= (k === 1 ? 3 : 2.5) ? 'hot' : v >= 2 ? 'warm' : '';
  return '<td class="' + c + '">' + v.toFixed(2) + '<span class="muted"> (' + (n || 0) + ')</span></td>';
}
function renderEtf() {
  const head = '<thead><tr><th>ETF</th><th>跟踪</th><th>现价</th><th>涨跌幅</th><th>成交额</th><th>1分钟倍数</th><th>5分钟倍数</th><th>最新分钟</th><th>明细</th><th>状态</th></tr></thead>';
  const body = state.etfs.map(r => {
    const c = pct(r);
    return '<tr><td>' + esc(r.name) + '<span class="code">' + esc(r.code) + '</span></td><td>' + esc(r.tracked) + '</td>' +
      '<td class="' + tone(c) + '">' + priceText(r.price, true) + '</td>' +
      '<td class="' + tone(c) + '">' + (c == null ? '—' : (c > 0 ? '+' : '') + c.toFixed(2) + '%') + '</td>' +
      '<td>' + cash(r.amount) + '</td>' + ratioCell(r.ratio1, r.n1, 1) + ratioCell(r.ratio5, r.n5, 5) +
      '<td class="muted">' + (r.ready ? esc(hhmm(r.minuteTime)) || '—' : '基准加载中') + '</td>' +
      '<td class="muted">' + esc(r.tickTime || '—') + '</td><td>' + stateTag(r) + '</td></tr>';
  }).join('');
  $('#etfTable').innerHTML = head + '<tbody>' + body + '</tbody>';
}

// ---------------- 异动 ----------------
async function renderEvents() {
  const sel = $('#eventDay');
  const today = (state.now || '').slice(0, 10);
  const days = [today].concat((state.history || []).filter(d => d !== today));
  if (sel.options.length !== days.length) {
    sel.innerHTML = days.map(d => '<option value="' + esc(d) + '">' + (d === today ? '今天 ' : '') + esc(d) + '</option>').join('');
    sel.value = eventDay || today;
  }
  let list = state.events;
  if (eventDay && eventDay !== today) {
    try { list = await api('/api/events?date=' + encodeURIComponent(eventDay)); } catch (e) { list = []; }
  }
  list = list.filter(e => filter === 'all' || (filter === 'alert' && e.alert) || (filter === 'live' && !e.review) || e.group === filter);
  if (!list.length) {
    $('#events').innerHTML = '<li class="empty">' + (state.events.length ? '没有符合筛选条件的记录' : '还没有异动记录。盘中出现异动时会显示在这里。') + '</li>';
    return;
  }
  $('#events').innerHTML = list.slice(0, 400).map(e => {
    const id = [e.time, e.code, e.kind, e.side].join('|');
    const open = openEvents.has(id);
    return '<li class="' + (e.alert ? 'alert' : '') + '"><div class="row" data-id="' + esc(id) + '" role="button" tabindex="0" aria-expanded="' + open + '">' +
      '<span class="t">' + esc(e.time.slice(11, 19)) + '</span><span>' + esc(e.name) + '</span>' +
      '<span class="k ' + (e.way > 0 || /买|强/.test(e.side) ? 'up' : e.way < 0 || /卖|弱/.test(e.side) ? 'down' : '') + '">' + esc(e.kind) + (e.side && e.group !== 'team' ? ' · ' + esc(e.side) : '') + '</span>' +
      (e.alert ? '<span class="tag" style="color:var(--up)">重点</span>' : '') + (e.review ? '<span class="tag">复盘</span>' : '') +
      '<span class="amt">' + (e.amount ? cash(e.amount) : esc(e.detail.split('，')[0])) + '</span></div>' +
      (open ? '<pre>' + esc(e.detail) + '</pre>' : '') + '</li>';
  }).join('');
}

// ---------------- 指数详情与图表 ----------------
async function loadBars(code, force) {
  const c = barsCache[code];
  if (c && !force && Date.now() - c.time < 60000) return c.rows;
  try {
    const rows = await api('/api/bars?code=' + code);
    barsCache[code] = {rows: rows, time: Date.now()};
    return rows;
  } catch (e) { return c ? c.rows : []; }
}
async function loadIntraday(code) {
  try { intradayCache[code] = await api('/api/intraday?code=' + code); } catch (e) { /* 保留旧数据 */ }
  return intradayCache[code] || {};
}
function aggregate(rows, kind) {
  if (kind === 'day') return rows;
  const out = [];
  const keyOf = d => {
    const t = new Date(d + 'T00:00:00');
    if (kind === 'month') return d.slice(0, 7);
    const day = (t.getDay() + 6) % 7; t.setDate(t.getDate() - day);
    return t.toISOString().slice(0, 10);
  };
  rows.forEach(r => {
    const k = keyOf(r[0]), last = out[out.length - 1];
    if (last && last.k === k) {
      last.r[0] = r[0]; last.r[2] = Math.max(last.r[2], r[2]); last.r[3] = Math.min(last.r[3], r[3]); last.r[4] = r[4];
      last.r[5] = (last.r[5] || 0) + (r[5] || 0);
    } else out.push({k: k, r: r.slice()});
  });
  return out.map(x => x.r);
}
const sma = (xs, n) => xs.map((_, i) => i + 1 < n ? null : xs.slice(i + 1 - n, i + 1).reduce((a, b) => a + b, 0) / n);
function ema(xs, n) { const k = 2 / (n + 1); let e = null; return xs.map(x => (e = e == null ? x : x * k + e * (1 - k))); }
function macd(closes) {
  const e26 = ema(closes, 26), dif = ema(closes, 12).map((v, i) => v - e26[i]);
  const dea = ema(dif, 9);
  return dif.map((v, i) => ({dif: v, dea: dea[i], hist: 2 * (v - dea[i])}));
}
function rsi(closes, n = 14) {
  let up = 0, down = 0; const out = [null];
  for (let i = 1; i < closes.length; i++) {
    const d = closes[i] - closes[i - 1];
    if (i <= n) { up += Math.max(d, 0); down += Math.max(-d, 0); out.push(i === n ? 100 - 100 / (1 + up / (down || 1e-9)) : null); if (i === n) { up /= n; down /= n; } continue; }
    up = (up * (n - 1) + Math.max(d, 0)) / n; down = (down * (n - 1) + Math.max(-d, 0)) / n;
    out.push(100 - 100 / (1 + up / (down || 1e-9)));
  }
  return out;
}
// 简化的缠论分笔：先做包含处理，再找顶底分型，相邻顶底至少隔 4 根合并 K 线且方向有效才连成一笔。
function strokes(rows) {
  const merged = []; let dir = 1;
  rows.forEach((r, i) => {
    const h = r[2], l = r[3], last = merged[merged.length - 1];
    if (last && ((h <= last.h && l >= last.l) || (h >= last.h && l <= last.l))) {
      if (dir > 0) { if (h > last.h) { last.h = h; last.hi = i; } if (l > last.l) { last.l = l; last.li = i; } }
      else { if (l < last.l) { last.l = l; last.li = i; } if (h < last.h) { last.h = h; last.hi = i; } }
      return;
    }
    if (last) dir = h > last.h ? 1 : -1;
    merged.push({h: h, l: l, hi: i, li: i});
  });
  const pts = [];
  for (let j = 1; j < merged.length - 1; j++) {
    const a = merged[j - 1], b = merged[j], c = merged[j + 1];
    const top = b.h > a.h && b.h > c.h, bottom = b.l < a.l && b.l < c.l;
    if (!top && !bottom) continue;
    const p = {s: top ? 1 : -1, v: top ? b.h : b.l, i: top ? b.hi : b.li, j: j};
    const last = pts[pts.length - 1];
    if (!last) pts.push(p);
    else if (last.s === p.s) { if ((p.v - last.v) * p.s > 0) pts[pts.length - 1] = p; }
    else if (p.j - last.j >= 4 && (p.v - last.v) * p.s > 0) pts.push(p);
  }
  return pts;
}

const W = 900, PAD_L = 8, PAD_R = 64;
const COLORS = {ma5: '#c98a1b', ma10: '#4e6ddd', ma20: '#9460bd', ma60: '#2f8f9d', dif: '#4e6ddd', dea: '#c98a1b', pen: '#d06b1f'};
function upColor() { return getComputedStyle(document.documentElement).getPropertyValue('--up').trim(); }
function downColor() { return getComputedStyle(document.documentElement).getPropertyValue('--down').trim(); }

function kline(all, info) {
  const N = 90, start = Math.max(0, all.length - N), rows = all.slice(start), n = rows.length;
  if (!n) return '<p class="muted">日线加载中…</p>';
  const closes = all.map(r => r[4]);
  const mas = {ma5: sma(closes, 5), ma10: sma(closes, 10), ma20: sma(closes, 20), ma60: sma(closes, 60)};
  const md = macd(closes), rs = rsi(closes);
  let hi = -Infinity, lo = Infinity, vmax = 0;
  rows.forEach((r, k) => {
    hi = Math.max(hi, r[2]); lo = Math.min(lo, r[3]); vmax = Math.max(vmax, r[5] || 0);
    if (flags.ma) Object.values(mas).forEach(m => { const v = m[start + k]; if (v != null) { hi = Math.max(hi, v); lo = Math.min(lo, v); } });
  });
  const pad = (hi - lo || 1) * .06; hi += pad; lo -= pad;
  const panes = [['price', 230], ['vol', 54]].concat(flags.macd ? [['macd', 74]] : []).concat(flags.rsi ? [['rsi', 64]] : []);
  let y0 = 8; const box = {};
  panes.forEach(([k, h]) => { box[k] = {top: y0, h: h}; y0 += h + 14; });
  const H = y0, cw = (W - PAD_L - PAD_R) / N, x = i => PAD_L + (i + (N - n) + .5) * cw;
  const py = v => box.price.top + box.price.h * (hi - v) / (hi - lo);
  const up = upColor(), down = downColor();
  let s = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="K 线图">';
  for (let g = 0; g <= 4; g++) {
    const v = hi - (hi - lo) * g / 4, yy = py(v);
    s += '<line class="gridline" x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + yy + '" y2="' + yy + '"/><text class="axis" x="' + (W - PAD_R + 6) + '" y="' + (yy + 3) + '">' + v.toFixed(2) + '</text>';
  }
  if (period === 'day' && info.support && info.pressure) {
    [['support', down], ['pressure', up]].forEach(([k, col]) => {
      const z = info[k], a = py(Math.min(hi, Math.max(lo, z[1]))), b = py(Math.max(lo, Math.min(hi, z[0])));
      if (b - a > 0) s += '<rect x="' + PAD_L + '" width="' + (W - PAD_L - PAD_R) + '" y="' + a + '" height="' + Math.max(2, b - a) + '" fill="' + col + '" opacity=".22"/>' +
        '<text class="axis" x="' + (PAD_L + 4) + '" y="' + (k === 'support' ? Math.max(b, a + 2) + 10 : a - 3) + '">' + (k === 'support' ? '支撑区' : '压力区') + '</text>';
    });
  }
  rows.forEach((r, i) => {
    const col = r[4] >= r[1] ? up : down, X = x(i), bw = Math.max(1, cw * .62);
    s += '<line x1="' + X + '" x2="' + X + '" y1="' + py(r[2]) + '" y2="' + py(r[3]) + '" stroke="' + col + '"/>';
    const top = py(Math.max(r[1], r[4])), bot = py(Math.min(r[1], r[4]));
    s += '<rect x="' + (X - bw / 2) + '" y="' + top + '" width="' + bw + '" height="' + Math.max(1, bot - top) + '" fill="' + (r[4] >= r[1] ? 'none' : col) + '" stroke="' + col + '"/>';
    if (r[5] && vmax) {
      const vh = box.vol.h * r[5] / vmax;
      s += '<rect x="' + (X - bw / 2) + '" y="' + (box.vol.top + box.vol.h - vh) + '" width="' + bw + '" height="' + vh + '" fill="' + col + '" opacity=".55"/>';
    }
  });
  const line = (vals, col, yf) => {
    let d = ''; vals.forEach((v, i) => { if (v != null) d += (d ? 'L' : 'M') + x(i).toFixed(1) + ' ' + yf(v).toFixed(1); });
    return d ? '<path d="' + d + '" fill="none" stroke="' + col + '" stroke-width="1.2"/>' : '';
  };
  if (flags.ma) Object.keys(mas).forEach(k => { s += line(mas[k].slice(start), COLORS[k], py); });
  if (flags.pen) {
    const pts = strokes(all).filter(p => p.i >= start);
    let d = ''; pts.forEach(p => { d += (d ? 'L' : 'M') + x(p.i - start).toFixed(1) + ' ' + py(p.v).toFixed(1); });
    if (d) s += '<path d="' + d + '" fill="none" stroke="' + COLORS.pen + '" stroke-width="1.6" stroke-dasharray="4 2"/>';
  }
  if (flags.macd) {
    const m = md.slice(start), b = box.macd;
    const ext = Math.max(...m.map(v => Math.max(Math.abs(v.dif), Math.abs(v.dea), Math.abs(v.hist)))) || 1;
    const my = v => b.top + b.h / 2 - (b.h / 2) * v / ext;
    s += '<line class="gridline" x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + my(0) + '" y2="' + my(0) + '"/><text class="axis" x="' + (W - PAD_R + 6) + '" y="' + (b.top + 10) + '">MACD</text>';
    m.forEach((v, i) => { const a = my(0), c = my(v.hist); s += '<line x1="' + x(i) + '" x2="' + x(i) + '" y1="' + a + '" y2="' + c + '" stroke="' + (v.hist >= 0 ? up : down) + '" stroke-width="' + Math.max(1, cw * .4) + '"/>'; });
    s += line(m.map(v => v.dif), COLORS.dif, my) + line(m.map(v => v.dea), COLORS.dea, my);
  }
  if (flags.rsi) {
    const b = box.rsi, ry = v => b.top + b.h * (100 - v) / 100;
    [30, 70].forEach(v => { s += '<line class="gridline" x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + ry(v) + '" y2="' + ry(v) + '"/><text class="axis" x="' + (W - PAD_R + 6) + '" y="' + (ry(v) + 3) + '">' + v + '</text>'; });
    s += '<text class="axis" x="' + (W - PAD_R + 6) + '" y="' + (b.top + 10) + '">RSI</text>' + line(rs.slice(start), COLORS.ma20, ry);
  }
  [[0, 'start'], [Math.floor(n / 2), 'middle'], [n - 1, 'end']].forEach(([i, a]) => { s += '<text class="axis" x="' + x(i) + '" y="' + (box.vol.top + box.vol.h + 11) + '" text-anchor="' + a + '">' + rows[i][0] + '</text>'; });
  s += '<rect id="hover" x="0" y="0" width="' + W + '" height="' + H + '" fill="transparent"/></svg>';
  kline.ctx = {rows: rows, x0: PAD_L, cw: cw, offset: N - n, mas: mas, start: start};
  return s;
}

function minuteX(hm) {
  const [h, m] = hm.split(':').map(Number), t = h * 60 + m;
  return t <= 690 ? Math.max(0, t - 570) : 120 + Math.max(0, t - 780);
}
function intradayChart(d, info) {
  const rows = d.rows || [];
  if (!rows.length) return '<p class="muted">' + esc(d.error || '分时加载中…') + '</p>';
  const prev = num(info.prev) ? info.prev : rows[0][1];
  let ext = Math.max(...rows.map(r => Math.abs(r[1] - prev))) || prev * .002;
  ext *= 1.15;
  const H = 260, top = 10, h = 230, x = hm => PAD_L + (W - PAD_L - PAD_R) * minuteX(hm) / 240, y = v => top + h / 2 - (h / 2) * (v - prev) / ext;
  const up = upColor(), down = downColor();
  let s = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="分时图">';
  [-1, -.5, 0, .5, 1].forEach(k => {
    const v = prev + ext * k, yy = y(v);
    s += '<line class="gridline" x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + yy + '" y2="' + yy + '"' + (k === 0 ? ' stroke-dasharray="3 3"' : '') + '/>' +
      '<text class="axis" x="' + (W - PAD_R + 6) + '" y="' + (yy + 3) + '">' + v.toFixed(2) + '</text>';
  });
  [['support', 0, down], ['pressure', 1, up]].forEach(([k, i, col]) => {
    const z = info[k]; if (!z) return; const v = z[i];
    if (Math.abs(v - prev) <= ext) s += '<line x1="' + PAD_L + '" x2="' + (W - PAD_R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="' + col + '" stroke-dasharray="6 3" opacity=".8"/><text class="axis" x="' + (PAD_L + 4) + '" y="' + (y(v) - 3) + '">' + (k === 'support' ? '支撑 ' : '压力 ') + v.toFixed(2) + '</text>';
  });
  let dpath = ''; rows.forEach(r => { dpath += (dpath ? 'L' : 'M') + x(r[0]).toFixed(1) + ' ' + y(r[1]).toFixed(1); });
  const last = rows[rows.length - 1][1];
  s += '<path d="' + dpath + '" fill="none" stroke="' + (last >= prev ? up : down) + '" stroke-width="1.4"/>';
  ['09:30', '11:30', '15:00'].forEach((t, i) => { s += '<text class="axis" x="' + x(t) + '" y="' + (H - 4) + '" text-anchor="' + ['start', 'middle', 'end'][i] + '">' + (i === 1 ? '11:30/13:00' : t) + '</text>'; });
  return s + '</svg>';
}

async function renderDetail() {
  const info = state.indices.find(r => r.code === selected);
  if (!info) return;
  const el = $('#detail'); el.hidden = false;
  const c = pct(info);
  const watch = info.watch ? (info.watch.side === 'up' ? '前次突破区 ' : '前次破位区 ') + zone(info.watch.zone) + '（' + esc(info.watch.since) + '）' : '无';
  if (!el.dataset.code || el.dataset.code !== selected) {
    el.dataset.code = selected;
    el.innerHTML = '<div class="dhead"><h2></h2><span class="big"></span><span class="chg"></span><button type="button" class="close ghost" aria-label="关闭详情">关闭</button></div>' +
      '<div class="facts"></div><div class="toolbar"><div class="seg" id="period">' +
      [['minute', '分时'], ['day', '日K'], ['week', '周K'], ['month', '月K']].map(([k, t]) => '<button type="button" data-p="' + k + '">' + t + '</button>').join('') +
      '</div><div class="toggles">' + [['ma', '均线'], ['macd', 'MACD'], ['rsi', 'RSI'], ['pen', '分笔']].map(([k, t]) => '<label><input type="checkbox" data-flag="' + k + '"> ' + t + '</label>').join('') +
      '</div></div><div class="legend" id="legend"></div><div class="chart" id="chart"></div>';
  }
  $('h2', el).innerHTML = esc(info.name) + '<span class="code">' + esc(info.code) + '</span>';
  $('.big', el).className = 'big ' + tone(c); $('.big', el).textContent = priceText(info.price);
  $('.chg', el).className = 'chg ' + tone(c); $('.chg', el).textContent = c == null ? '' : (c > 0 ? '+' : '') + c.toFixed(2) + '%';
  $('.facts', el).innerHTML = '<span>支撑区 <b>' + zone(info.support) + '</b></span><span>压力区 <b>' + zone(info.pressure) + '</b></span>' +
    '<span>MA20 <b>' + fix(info.ma20) + '</b></span><span>MA60 <b>' + fix(info.ma60) + '</b></span><span>基准日 <b>' + esc(info.base || '—') + '</b></span>' +
    '<span>观察 <b>' + watch + '</b></span><span>来源 <b>' + esc(info.source || '—') + '</b> ' + esc(hhmm(info.time)) + '</span>' +
    (info.warning ? '<span class="err">' + esc(info.warning) + '</span>' : '');
  $$('#period button', el).forEach(b => b.classList.toggle('on', b.dataset.p === period));
  $$('[data-flag]', el).forEach(i => { i.checked = !!flags[i.dataset.flag]; i.parentElement.style.display = period === 'minute' ? 'none' : ''; });
  const chart = $('#chart', el), code = selected;
  if (period === 'minute') {
    const d = await loadIntraday(code);
    if (code !== selected || period !== 'minute') return;
    chart.innerHTML = intradayChart(d, info);
    $('#legend').textContent = d.rows && d.rows.length ? '分时 · ' + (d.source || '') + ' · ' + d.date + ' · 虚线为昨收、支撑与压力' : '';
  } else {
    const rows = aggregate(await loadBars(code), period);
    if (code !== selected || period === 'minute') return;
    chart.innerHTML = kline(rows, info);
    legend(-1);
  }
}
function legend(i) {
  const ctx = kline.ctx; if (!ctx) return;
  const r = ctx.rows[i < 0 ? ctx.rows.length - 1 : i]; if (!r) return;
  const k = ctx.start + (i < 0 ? ctx.rows.length - 1 : i);
  let html = '<span>' + esc(r[0]) + '</span><span>开 ' + fix(r[1]) + '</span><span>高 ' + fix(r[2]) + '</span><span>低 ' + fix(r[3]) + '</span><span>收 ' + fix(r[4]) + '</span>';
  if (flags.ma) ['ma5', 'ma10', 'ma20', 'ma60'].forEach(m => { html += '<span><i style="background:' + COLORS[m] + '"></i>' + m.toUpperCase() + ' ' + fix(ctx.mas[m][k]) + '</span>'; });
  $('#legend').innerHTML = html;
}

// ---------------- 事件绑定 ----------------
function selectTab(t) {
  tab = t;
  $$('.tabs button').forEach(b => b.setAttribute('aria-selected', String(b.dataset.tab === t)));
  $$('.panel').forEach(p => { p.hidden = p.id !== 'tab-' + t; });
  lastSig = ''; render();
}
document.addEventListener('click', e => {
  const tabBtn = e.target.closest('.tabs button'); if (tabBtn) return selectTab(tabBtn.dataset.tab);
  const row = e.target.closest('#indexTable tbody tr'); if (row) { openIndex(row.dataset.code); return; }
  if (e.target.closest('#detail .close')) { selected = ''; $('#detail').hidden = true; $('#detail').dataset.code = ''; renderIndex(); return; }
  const p = e.target.closest('#period button'); if (p) { period = p.dataset.p; renderDetail(); return; }
  const f = e.target.closest('#eventFilter button');
  if (f) { filter = f.dataset.f; $$('#eventFilter button').forEach(b => b.classList.toggle('on', b === f)); renderEvents(); return; }
  const ev = e.target.closest('.events .row');
  if (ev) { const id = ev.dataset.id; openEvents.has(id) ? openEvents.delete(id) : openEvents.add(id); renderEvents(); }
});
document.addEventListener('keydown', e => {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const row = e.target.closest('#indexTable tbody tr, .events .row');
  if (row) { e.preventDefault(); row.click(); }
});
document.addEventListener('change', e => {
  if (e.target.dataset.flag) { flags[e.target.dataset.flag] = e.target.checked; renderDetail(); }
  if (e.target.id === 'eventDay') { eventDay = e.target.value; renderEvents(); }
});
document.addEventListener('mousemove', e => {
  if (e.target.id !== 'hover' || !kline.ctx) return;
  const svg = e.target.ownerSVGElement, pt = svg.createSVGPoint(); pt.x = e.clientX; pt.y = e.clientY;
  const loc = pt.matrixTransform(svg.getScreenCTM().inverse()), ctx = kline.ctx;
  legend(Math.max(0, Math.min(ctx.rows.length - 1, Math.floor((loc.x - ctx.x0) / ctx.cw) - ctx.offset)));
});
function openIndex(code) {
  selected = code; $('#detail').dataset.code = '';
  renderIndex(); renderDetail();
  $('#detail').scrollIntoView({behavior: 'smooth', block: 'start'});
}
$('#refresh').addEventListener('click', async () => {
  try { await api('/api/refresh', {}); barsCache = {}; toast('已请求刷新'); setTimeout(poll, 1200); } catch (e) { toast('刷新失败'); }
});
$('#notify').addEventListener('change', async e => {
  try { await api('/api/notify', {on: e.target.checked}); toast(e.target.checked ? '已开启提醒' : '已关闭提醒'); } catch (err) { toast('设置失败'); }
});
$('#test').addEventListener('click', async () => {
  try { const r = await api('/api/test-notify', {}); toast(r.ok ? '已发送测试通知，如果没看到请检查通知权限' : '发送失败，请检查推送配置'); } catch (e) { toast('发送失败'); }
});

poll();
setInterval(poll, 3000);
document.addEventListener('visibilitychange', poll);
setInterval(() => { if (tab === 'index' && selected && period === 'minute' && !document.hidden) renderDetail(); }, 15000);
