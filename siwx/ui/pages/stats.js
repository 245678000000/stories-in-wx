/* 聊天统计页 —— 账号来自全局账号卡（SX.getAccount），本页不再自选 */
import { createDropdown, createDatePicker } from '/widgets.js?v=2026100601';
import {
  mountWrappedAnnual,
  unmountWrappedAnnual,
  exportWrappedAnnualHtml,
  exportWrappedAnnualImagesZip,
  getWrappedPrivacyState,
} from './annual_wrapped.js?v=2026120903';

const { esc, fmtDate, fetchJSON, getAccount, go, toast } = window.SX;

function el(id) { return document.getElementById(id); }
function nf(n) { return (Number(n) || 0).toLocaleString('zh-CN'); }

let account = null;
let viewMode = 'annual';         // 'annual' 年度报告 / 'overview' 常规统计
let lastData = null;
let lastAnnual = null;
let yearList = [];               // [{ year, chat_total, sns_total, sns_my_posts }]（点击年份按钮时按需拉取）
let yearsLoading = false;
let yearMenuOpen = false;
let _yearDocClick = null;
let _yearKeyDown = null;
let selectedYear = null;
let busy = false;
let pendingLoad = 0;             // busy 期间用户又改了筛选：0 无 / 1 普通刷新 / 2 强刷
let rangeDrop = null;
let startPick = null;
let endPick = null;

/* 页面存活哨兵：切页后仍在飞的异步回调就此止步 */
function gone() { return !document.getElementById('st-body'); }

/* ── SVG 小工具 ─────────────────────────────────────────── */
function svg(w, h, inner, cls) {
  return `<svg class="st-chart ${cls || ''}" viewBox="0 0 ${w} ${h}"
    preserveAspectRatio="xMidYMid meet" role="img">${inner}</svg>`;
}

/* 动画工具：用 CSS 变量把目标值交给样式表，由 CSS transition 补间 */
const animQueue = [];

/** 让元素在下一帧从 from 过渡到 to（写 CSS 变量，样式表负责 transition） */
function animVar(node, prop, from, to, delay) {
  if (!node) return;
  node.style.setProperty(prop, from);
  animQueue.push(() => {
    if (!node.isConnected) return;
    node.style.transitionDelay = (delay || 0) + 'ms';
    node.style.setProperty(prop, to);
  });
}

/** 统一冲刷动画队列：两帧后统一触发 */
function flushAnim() {
  requestAnimationFrame(() => requestAnimationFrame(() => {
    animQueue.forEach(fn => { try { fn(); } catch (e) { /* 忽略单点失败 */ } });
    animQueue.length = 0;
  }));
}

/* ── 环形图（类型分布）────────────────────────────────────── */
function donut(groups) {
  // 色板只有 8 档：超过 8 类时合并为「其他」，避免扇区与图例撞色
  if (groups.length > 8) {
    const head = groups.slice(0, 7);
    const rest = groups.slice(7);
    groups = head.concat([{ label: `其他（${rest.length} 类）`, count: rest.reduce((s, g) => s + g.count, 0) }]);
  }
  const total = groups.reduce((s, g) => s + g.count, 0) || 1;
  const size = 190, cx = size / 2, cy = size / 2;
  const r = 68, sw = 26;
  const C = 2 * Math.PI * r;
  let offset = 0;

  const arcs = groups.map((g, i) => {
    const frac = g.count / total;
    const len = Math.max(0, frac * C - 1.5);
    const seg = `<circle class="st-arc st-shade-${i % 8}" cx="${cx}" cy="${cy}" r="${r}" fill="none"
      stroke-width="${sw}"
      stroke-dasharray="${len} ${C - len}"
      stroke-dashoffset="${-offset}"
      data-i="${i}"
      transform="rotate(-90 ${cx} ${cy})"
      style="--dash:${len}"><title>${esc(g.label)}：${nf(g.count)} 条</title></circle>`;
    offset += frac * C;
    return seg;
  }).join('');

  const hole = `<circle cx="${cx}" cy="${cy}" r="${r - sw / 2 - 1}" fill="var(--card)"></circle>`;
  const txt = `<text class="st-donut-val" x="${cx}" y="${cy - 4}" text-anchor="middle"
      style="font-size:22px;font-weight:700;fill:var(--text)">${nf(total)}</text>
    <text x="${cx}" y="${cy + 15}" text-anchor="middle"
      style="font-size:11px">条消息</text>`;

  return `<div class="st-donut-wrap">
    <div class="st-donut">${svg(size, size, arcs + hole + txt)}</div>
    <div class="st-legend">${groups.map((g, i) => `
      <div class="st-leg" style="--i:${i}">
        <span class="sw st-shade-${i % 8}"></span>
        <span class="nm">${esc(g.label)}</span>
        <span class="ct">${nf(g.count)}</span>
        <span class="pc">${(g.count / total * 100).toFixed(1)}%</span>
      </div>`).join('')}</div>
  </div>`;
}

/* ── 月度趋势柱状图 ───────────────────────────────────────── */
function monthBars(items) {
  if (!items.length) return '<div class="st-empty">该范围内没有数据</div>';
  const W = 900, H = 260;
  const padL = 52, padR = 14, padT = 18, padB = 46;
  const iw = W - padL - padR, ih = H - padT - padB;
  const max = Math.max(...items.map(d => d.count), 1);

  let grid = '', yl = '';
  for (let i = 0; i <= 4; i++) {
    const v = max * i / 4;
    const y = padT + ih - (v / max) * ih;
    grid += `<line class="grid" x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}"></line>`;
    yl += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end"
      style="font-size:10.5px">${nf(Math.round(v))}</text>`;
  }

  const bw = Math.max(3, Math.min(38, iw / items.length * 0.62));
  const step = iw / items.length;
  const bars = items.map((d, i) => {
    const h = Math.max(1, (d.count / max) * ih);
    const x = padL + step * i + (step - bw) / 2;
    const isTop = d.count === max;
    return `<rect class="bar-grow ${isTop ? 'bar' : 'bar-dim'}"
      x="${x.toFixed(1)}" y="${(padT + ih - h).toFixed(1)}" width="${bw.toFixed(1)}"
      height="${h.toFixed(1)}"
      rx="2" style="--grow:${(h / ih).toFixed(4)};--i:${i}">
      <title>${esc(d.month)}：${nf(d.count)} 条</title></rect>`;
  }).join('');

  const every = Math.ceil(items.length / Math.floor(iw / 52)) || 1;
  const xl = items.map((d, i) => {
    if (i % every) return '';
    const x = padL + step * i + step / 2;
    return `<text x="${x.toFixed(1)}" y="${H - padB + 17}" text-anchor="middle"
      style="font-size:10.5px">${esc(d.month.slice(2))}</text>`;
  }).join('');

  return svg(W, H,
    grid + yl +
    `<line class="axis" x1="${padL}" y1="${padT + ih}" x2="${W - padR}" y2="${padT + ih}"></line>`
    + bars + xl);
}

/* ── 24 小时活跃度柱状图 ──────────────────────────────────── */
function hourBars(hours) {
  const W = 900, H = 230;
  const padL = 50, padR = 14, padT = 18, padB = 40;
  const iw = W - padL - padR, ih = H - padT - padB;
  const max = Math.max(...hours, 1);
  const peak = hours.indexOf(max);

  let grid = '', yl = '';
  for (let i = 0; i <= 4; i++) {
    const v = max * i / 4;
    const y = padT + ih - (v / max) * ih;
    grid += `<line class="grid" x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}"></line>`;
    yl += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end"
      style="font-size:10.5px">${nf(Math.round(v))}</text>`;
  }

  const step = iw / 24;
  const bw = Math.max(4, step * 0.66);
  const bars = hours.map((v, i) => {
    const h = Math.max(1, (v / max) * ih);
    const x = padL + step * i + (step - bw) / 2;
    const cls = i === peak ? 'bar' : 'bar-dim';
    return `<rect class="bar-grow ${cls}" x="${x.toFixed(1)}" y="${(padT + ih - h).toFixed(1)}"
      width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="2"
      style="--grow:${(h / ih).toFixed(4)};--i:${i}">
      <title>${String(i).padStart(2, '0')}:00 — ${nf(v)} 条</title></rect>`;
  }).join('');

  const xl = hours.map((_, i) => (i % 3 ? '' :
    `<text x="${(padL + step * i + step / 2).toFixed(1)}" y="${H - padB + 17}"
      text-anchor="middle" style="font-size:10.5px">${String(i).padStart(2, '0')}</text>`
  )).join('');

  const px = padL + step * peak + step / 2;
  const peakH = (hours[peak] / max) * ih;
  const mark = `<text x="${px.toFixed(1)}" y="${(padT + ih - peakH - 7).toFixed(1)}"
    text-anchor="middle" class="lbl" style="font-size:11px">峰值 ${String(peak).padStart(2, '0')}:00</text>`;

  return svg(W, H,
    grid + yl +
    `<line class="axis" x1="${padL}" y1="${padT + ih}" x2="${W - padR}" y2="${padT + ih}"></line>`
    + bars + xl + mark);
}

/* ── 星期分布（横向条）────────────────────────────────────── */
function weekdayBars(days) {
  const names = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
  const max = Math.max(...days, 1);
  return `<div class="st-week-rows">${
    days.map((v, i) => `
    <div class="st-mini">
      <span class="st-week-name">${names[i]}</span>
      <span class="track"><span class="fill" data-w="${(v / max * 100).toFixed(1)}"
        style="--i:${i}"></span></span>
      <span class="st-week-num">${nf(v)}</span>
    </div>`).join('')
  }</div>`;
}

/* ── 排行表 ───────────────────────────────────────────────── */
function rankTable(rows, maxLabel) {
  if (!rows.length) return '<div class="st-empty">暂无数据</div>';
  const max = Math.max(...rows.map(r => r.count), 1);
  return `<table class="st-table">
    <thead><tr><th></th><th>${esc(maxLabel)}</th><th class="col-share">占比</th>
    <th class="col-num">消息数</th></tr></thead>
    <tbody>${rows.map((r, i) => `
      <tr style="--i:${i}">
        <td class="idx">${i + 1}</td>
        <td class="nm">${esc(r.name)}${
          r.wxid && r.wxid !== r.name
            ? `<span class="st-wxid mono">${esc(r.wxid)}</span>` : ''}</td>
        <td><span class="st-mini"><span class="track">
          <span class="fill" data-w="${(r.count / max * 100).toFixed(1)}"></span>
        </span></span></td>
        <td class="num">${nf(r.count)}</td>
      </tr>`).join('')}</tbody>
  </table>`;
}

/* ── 渲染整页 ─────────────────────────────────────────────── */
function render(d) {
  const span = d.span || {};
  const durDays = span.max && span.min ? Math.round((span.max - span.min) / 86400) : 0;
  const cards = [
    ['消息总数', nf(d.total), d.shards ? `来自 ${d.shards} 个分片` : ''],
    ['会话数', nf(d.chat_count), '有消息的会话'],
    ['时间跨度', durDays ? `${durDays} 天` : '—',
      span.min ? `${fmtDate(span.min)} 起` : ''],
    ['日均消息', nf(d.per_day), '按跨度估算'],
    ['最活跃时段', `${String(d.peak_hour).padStart(2, '0')}:00`,
      '当天消息最多的小时'],
    ['最活跃星期', ['周一', '周二', '周三', '周四', '周五', '周六', '周日'][d.peak_weekday] || '—', ''],
  ];

  const topSenders = (d.top_senders || []).slice(0, 12);

  const body = el('st-body');
  if (!body) return;
  body.innerHTML = `
    <div class="st-cards">${cards.map((c, i) => `
      <div class="st-card" style="--i:${i}">
        <div class="k">${esc(c[0])}</div>
        <div class="v">${esc(c[1])}</div>
        ${c[2] ? `<div class="s">${esc(c[2])}</div>` : ''}
      </div>`).join('')}</div>

    <div class="st-grid">
      <div class="st-panel" style="--i:0">
        <div class="st-panel-head"><h2>消息类型分布</h2>
          <span class="hint">${(d.type_groups || []).length} 类</span></div>
        ${(d.type_groups || []).length ? donut(d.type_groups)
          : '<div class="st-empty">暂无数据</div>'}
      </div>

      <div class="st-panel" style="--i:1">
        <div class="st-panel-head"><h2>星期活跃度</h2>
          <span class="hint">累计消息量</span></div>
        ${weekdayBars(d.by_weekday || [0, 0, 0, 0, 0, 0, 0])}
        <div class="st-tip">周末通常消息更集中；工作日分布更平缓。</div>
      </div>

      <div class="st-panel st-full" style="--i:2">
        <div class="st-panel-head"><h2>月度消息趋势</h2>
          <span class="hint">绿柱 = 峰值月份</span></div>
        ${monthBars(d.by_month || [])}
      </div>

      <div class="st-panel st-full" style="--i:3">
        <div class="st-panel-head"><h2>24 小时活跃度</h2>
          <span class="hint">按消息发送时间统计</span></div>
        ${hourBars(d.by_hour || new Array(24).fill(0))}
      </div>

      <div class="st-panel st-full" style="--i:4">
        <div class="st-panel-head"><h2>私聊发送者排行</h2>
          <span class="hint">Top ${topSenders.length} · 仅私聊</span></div>
        ${rankTable(topSenders, '联系人')}
        <div class="st-tip">${esc(d.top_senders_note || '仅统计私聊')}；
          按会话聚合，昵称取自联系人备注/微信昵称。</div>
      </div>
    </div>`;

  startAnimations();

  const meta = el('st-meta');
  if (meta) {
    meta.textContent = (account ? `${account} · ` : '') +
      (d.generated_at ? `统计于 ${SX.timeStr(d.generated_at * 1000)}` : '');
  }
}

/** 把 data-w / --grow 之类的目标值交给 CSS 过渡，避免首帧被"瞬移" */
function startAnimations() {
  const body = el('st-body');
  if (!body) return;

  body.querySelectorAll('.st-mini .fill[data-w]').forEach((n, i) => {
    animVar(n, 'width', '0%', n.dataset.w + '%', i * 45);
  });
  body.querySelectorAll('.bar-grow').forEach((n, i) => {
    const g = n.style.getPropertyValue('--grow') || '1';
    animVar(n, '--sy', '0', g, i * 18);
  });
  body.querySelectorAll('.st-arc').forEach((n, i) => {
    animVar(n, '--arc', '0', '1', i * 90);
  });
  body.querySelectorAll('.st-card .v, .st-donut-val').forEach((n, i) => {
    const raw = n.textContent || '';
    if (raw.includes(':')) return;         // 「21:00」这类时间不是数值，滚动会毁成 2,100
    const target = Number(raw.replace(/[^\d.]/g, ''));
    if (!target) return;
    // 保留单位后缀（如「365 天」的「 天」、百分号）：此前直接置 0 再只写数字，单位被抹掉
    const unit = (raw.match(/[^\d.,]+/) || [''])[0];
    n.textContent = '0' + unit;
    animVar(n, 'opacity', '1', '1', 0);
    countUp(n, target, i * 60, raw.includes('.'), unit);
  });

  flushAnim();
}

/** 数字滚动动画（带千分位；unit 为需要保留的单位后缀） */
function countUp(node, target, delay, keepDecimal, unit) {
  const dur = 700;
  const suffix = unit || '';
  const fmt = (v) => (keepDecimal
    ? v.toLocaleString('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 1 })
    : Math.round(v).toLocaleString('zh-CN')) + suffix;
  setTimeout(() => {
    if (!node.isConnected) return;
    let t0 = null;
    const step = (ts) => {
      if (!node.isConnected) return;
      if (t0 === null) t0 = ts;
      const p = Math.min(1, (ts - t0) / dur);
      const e = 1 - Math.pow(1 - p, 3);
      node.textContent = fmt(target * e);
      if (p < 1) requestAnimationFrame(step);
      else node.textContent = fmt(target);
    };
    requestAnimationFrame(step);
  }, delay);
}

/* ── 数据加载 ─────────────────────────────────────────────── */
/* Date → 'YYYY-MM-DD'（本地时区）：与 SX.fmtDate 同一份实现；
   结果作为 DatePicker 值/后端参数，格式保持 YYYY-MM-DD 不变 */
function dateStr(d) {
  return fmtDate(d);
}

function rangeStart(months) {
  if (!months) return null;
  const d = new Date();
  d.setMonth(d.getMonth() - months);
  return dateStr(d);
}

function currentRange() {
  const v = rangeDrop ? rangeDrop.value : 'all';
  if (v === 'custom') {
    let start = startPick && startPick.value ? startPick.value : null;
    let end = endPick && endPick.value ? endPick.value : null;
    if (start && end && start > end) {
      // 起止倒置：交换并回写日期框，用户看到的就是实际生效的范围
      const t = start; start = end; end = t;
      if (startPick && endPick) { startPick.value = start; endPick.value = end; }
      toast('起止日期写反了，已自动交换');
    }
    return { start, end };
  }
  if (v === 'all') return { start: null, end: null };
  return { start: rangeStart(Number(v)), end: null };
}

function setEmpty(show, html) {
  const box = el('st-empty');
  if (!box) return;
  if (html != null) box.innerHTML = html;
  box.classList.toggle('hidden', !show);
}

async function load(force) {
  if (!account) return;
  if (busy) {                     // 加载中改筛选：记下来，本轮结束后补跑
    pendingLoad = Math.max(pendingLoad, force ? 2 : 1);
    return;
  }
  busy = true;
  const rf = el('st-refresh');
  if (rf) rf.disabled = true;
  const body = el('st-body');
  if (force || !lastData) {
    setEmpty(false);
    if (body) {
      body.innerHTML = `<div class="st-loading">${
        force ? '正在重新统计，请稍候…' : '正在统计…'}</div>`;
    }
  } else {
    // 已有数据时后台更新：给一个可见的进行中标记，正文保持可读
    const m = el('st-meta');
    if (m) m.textContent = '正在更新…';
  }

  const { start, end } = currentRange();
  const qs = new URLSearchParams({ account });
  if (start) qs.set('start', start);
  if (end) qs.set('end', end);
  if (force) qs.set('refresh', '1');

  try {
    const d = await fetchJSON(`/api/stats/overview?${qs}`);
    if (gone()) return;
    lastData = d;
    setEmpty(false);
    render(d);
  } catch (e) {
    if (gone()) return;
    // 失败时保留上次成功的数据，避免整页被清空
    if (lastData) {
      const m = el('st-meta');
      if (m) m.textContent = '';
      setEmpty(true, `<div class="st-err">统计失败：${esc(e.message)}（下方为上次结果）</div>`);
    } else {
      if (body) body.innerHTML = '';
      setEmpty(true, `<div class="st-err">统计失败：${esc(e.message)}</div>
        <div class="st-retry"><button class="btn" id="st-retry" type="button">重试</button></div>`);
      el('st-retry')?.addEventListener('click', () => load(true));
    }
  } finally {
    busy = false;
    if (rf) rf.disabled = false;
    if (pendingLoad) {
      const f = pendingLoad > 1;
      pendingLoad = 0;
      load(f);
    }
  }
}

/* ── 年度报告：头像 / 365 天热力图 / 完整年报渲染 / HTML 导出 ── */
function avaHtml(wxid, name, cls) {
  const initial = ((name || wxid || '?').replace(/^wxid_/, '').trim()[0] || '?').toUpperCase();
  const src = `/api/chat/avatar?account=${encodeURIComponent(account)}&username=${encodeURIComponent(wxid || '')}`;
  return `<span class="${cls}"><span>${esc(initial)}</span><img src="${src}" alt="" loading="lazy" onerror="this.remove()"></span>`;
}

function renderHeatmap(year, pairs) {
  const map = new Map();
  const vals = [];
  for (const [d, c] of (pairs || [])) {
    map.set(d, c);
    if (c > 0) vals.push(c);
  }
  vals.sort((a, b) => a - b);
  const q = (p) => vals.length ? vals[Math.min(vals.length - 1, Math.floor(vals.length * p))] : 1;
  const t1 = Math.max(1, q(0.25));
  const t2 = Math.max(t1 + 1, q(0.55));
  const t3 = Math.max(t2 + 1, q(0.82));
  const level = (c) => {
    if (!c) return 0;
    if (c <= t1) return 1;
    if (c <= t2) return 2;
    if (c <= t3) return 3;
    return 4;
  };

  const jan1 = new Date(year, 0, 1);
  const dec31 = new Date(year, 11, 31);
  // 周一=0 .. 周日=6
  const startDow = (jan1.getDay() + 6) % 7;
  const cell = 12, gap = 3, step = cell + gap;
  const padL = 30, padT = 22;

  let rects = '';
  let monthLabels = '';
  let lastMon = -1;
  let maxCol = 0;
  const cur = new Date(year, 0, 1);
  let dayIndex = 0;
  while (cur <= dec31) {
    const col = Math.floor((startDow + dayIndex) / 7);
    const row = (startDow + dayIndex) % 7;
    if (col > maxCol) maxCol = col;
    const m = cur.getMonth();
    const dStr = `${year}-${String(m + 1).padStart(2, '0')}-${String(cur.getDate()).padStart(2, '0')}`;
    const cnt = map.get(dStr) || 0;
    const lv = level(cnt);
    const x = padL + col * step;
    const y = padT + row * step;
    if (m !== lastMon) {
      lastMon = m;
      monthLabels += `<text x="${x}" y="13" style="font-size:10.5px">${m + 1}月</text>`;
    }
    rects += `<rect class="an-hm-cell an-hm-lv${lv}" x="${x}" y="${y}" width="${cell}" height="${cell}">
      <title>${dStr}：${nf(cnt)} 条消息</title></rect>`;
    cur.setDate(cur.getDate() + 1);
    dayIndex += 1;
  }

  const W = padL + (maxCol + 1) * step + 6;
  const H = padT + 7 * step + 4;
  const weekLabels = [['一', 0], ['三', 2], ['五', 4], ['日', 6]].map(([t, r]) =>
    `<text x="${padL - 8}" y="${padT + r * step + 10}" text-anchor="end" style="font-size:10px">${t}</text>`
  ).join('');

  return `<div class="an-hm-wrap">
    <svg class="st-chart an-hm-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${year} 年每日聊天热力图">
      ${monthLabels}${weekLabels}${rects}
    </svg>
  </div>
  <div class="an-hm-foot">
    <span>共点亮 ${vals.length} 个有聊天的日子 · 悬停方格查看单日精确消息数</span>
    <span class="an-hm-legend">少
      <span class="an-hm-swatch an-hm-lv0"></span>
      <span class="an-hm-swatch an-hm-lv1"></span>
      <span class="an-hm-swatch an-hm-lv2"></span>
      <span class="an-hm-swatch an-hm-lv3"></span>
      <span class="an-hm-swatch an-hm-lv4"></span>多
    </span>
  </div>`;
}

function renderAnnualContacts(rows) {
  if (!rows || !rows.length) return '<div class="st-empty">该年份暂无私聊互动记录</div>';
  const max = Math.max(...rows.map(r => r.count), 1);
  return `<table class="st-table">
    <thead><tr>
      <th></th><th>好友</th><th class="col-share">占比</th>
      <th class="col-num">陪伴天数</th><th class="col-num">单日最高</th><th class="col-num">全年消息</th>
    </tr></thead>
    <tbody>${rows.map((r, i) => `
      <tr style="--i:${i}">
        <td class="idx">${i + 1}</td>
        <td class="nm">
          <div class="an-contact-cell">
            ${avaHtml(r.wxid, r.name, 'an-table-ava')}
            <div style="min-width:0">
              <div>${esc(r.name)}</div>
              <span class="an-contact-meta">${r.first_day ? `${esc(r.first_day.slice(5))} ~ ${esc(r.last_day.slice(5))}` : ''} · 占私聊 ${r.share}%</span>
            </div>
          </div>
        </td>
        <td><span class="st-mini"><span class="track">
          <span class="fill" data-w="${(r.count / max * 100).toFixed(1)}"></span>
        </span></span></td>
        <td class="num">${nf(r.active_days)} 天</td>
        <td class="num" title="${esc(r.peak_day || '')}">${nf(r.peak_day_count)}</td>
        <td class="num">${nf(r.count)}</td>
      </tr>`).join('')}</tbody>
  </table>`;
}

function renderMiniRank(rows, unit) {
  if (!rows || !rows.length) return '<div class="st-empty">暂无互动记录</div>';
  return `<div class="an-mini-list">${rows.map((r, i) => `
    <div class="an-mini-row">
      <span class="dim" style="width:18px;text-align:right">${i + 1}</span>
      ${avaHtml(r.wxid, r.name, 'an-table-ava')}
      <span class="nm" title="${esc(r.name)}">${esc(r.name)}</span>
      <span class="ct">${nf(r.count)} ${esc(unit)}</span>
    </div>`).join('')}</div>`;
}

function renderAnnual(rep) {
  const body = el('st-body');
  if (!body) return;

  // 若后端已返回七幕电影级年度数据，直接挂载沉浸式七幕舞台
  if (rep && rep.wrapped) {
    mountWrappedAnnual(body, rep, {
      onExport: () => exportAnnualHtml(rep),
      onExportImages: (priv) => exportWrappedAnnualImagesZip(rep, { privacy: priv }),
    });
    const meta = el('st-meta');
    if (meta) {
      const genAt = SX.timeStr((rep.generated_at || Date.now() / 1000) * 1000);
      const tag = rep.from_cache ? '已缓存' : '已更新';
      meta.textContent = `${rep.year} 年度七幕典藏 · ${tag}（生成于 ${genAt}）`;
    }
    return;
  }

  unmountWrappedAnnual();
  const c = rep.chat || {};
  const s = rep.sns || {};
  const p = rep.persona || {};
  const year = rep.year;

  const yoyHtml = c.yoy_pct === null || c.yoy_pct === undefined
    ? ''
    : `<span class="an-yoy ${c.yoy_pct >= 0 ? 'up' : 'down'}">${c.yoy_pct >= 0 ? '↑ +' : '↓ '}${c.yoy_pct}%</span>`;

  const streak = c.longest_streak || {};
  const busiest = c.busiest_day || {};
  const top1 = (c.top_contacts || [])[0] || null;
  const late = c.late_night || {};
  const attendPct = c.days_in_year ? Math.round((c.active_days || 0) / c.days_in_year * 100) : 0;

  // 朋友圈篇章
  let snsHtml = '';
  if (s.available) {
    const snsMonths = (s.by_month || new Array(12).fill(0)).map((cnt, i) => ({
      month: `${year}-${String(i + 1).padStart(2, '0')}`,
      count: cnt,
    }));
    const topPostsHtml = (s.top_posts || []).length
      ? `<div class="an-sns-posts">${s.top_posts.map(pt => `
          <div class="an-sns-post">
            <div class="an-sns-post-date">${esc(pt.date)}${pt.media_count ? ` · ${pt.media_count} 个媒体` : ''}</div>
            <div class="an-sns-post-txt">${esc(pt.text)}</div>
            <div class="an-sns-post-meta">
              <span>❤️ ${nf(pt.likes)} 赞</span>
              <span>💬 ${nf(pt.comments)} 评</span>
            </div>
          </div>`).join('')}</div>`
      : '<div class="st-empty">该年份暂未发现本人发布的朋友圈动态</div>';

    const locHtml = (s.locations || []).length
      ? `<div class="an-loc-list">${s.locations.map(l =>
          `<span class="an-loc-pill">📍 ${esc(l.name)} × ${l.count}</span>`).join('')}</div>`
      : '';

    snsHtml = `
      <div class="an-section-title">
        <h2>🌅 ${year} 年度朋友圈足迹</h2>
        <span class="hint">统计自已解密的本地朋友圈库 sns.db</span>
      </div>
      <div class="st-cards">
        <div class="st-card" style="--i:0">
          <div class="k">本人发布动态</div>
          <div class="v">${nf(s.my_posts)}</div>
          <div class="s">配图 ${nf(s.my_images)} 张 · 视频 ${nf(s.my_videos)} 条</div>
        </div>
        <div class="st-card" style="--i:1">
          <div class="k">收获互动</div>
          <div class="v">${nf((s.my_likes_received || 0) + (s.my_comments_received || 0))}</div>
          <div class="s">获赞 ${nf(s.my_likes_received)} · 评论 ${nf(s.my_comments_received)}</div>
        </div>
        <div class="st-card" style="--i:2">
          <div class="k">送出互动</div>
          <div class="v">${nf((s.my_likes_given || 0) + (s.my_comments_given || 0))}</div>
          <div class="s">点赞 ${nf(s.my_likes_given)} · 评论 ${nf(s.my_comments_given)}</div>
        </div>
        <div class="st-card" style="--i:3">
          <div class="k">年度刷圈总量</div>
          <div class="v">${nf(s.timeline_total)}</div>
          <div class="s">覆盖 ${nf(s.active_friends)} 位好友动态</div>
        </div>
      </div>

      <div class="st-grid">
        <div class="st-panel st-full" style="--i:0">
          <div class="st-panel-head">
            <h2>年度最热朋友圈 Top ${(s.top_posts || []).length}</h2>
            <span class="hint">按点赞与评论互动热度排序</span>
          </div>
          ${topPostsHtml}
          ${locHtml}
        </div>

        <div class="st-panel" style="--i:1">
          <div class="st-panel-head"><h2>❤️ 铁杆点赞王</h2><span class="hint">给你的朋友圈点赞最多</span></div>
          ${renderMiniRank(s.top_likers, '赞')}
        </div>

        <div class="st-panel" style="--i:2">
          <div class="st-panel-head"><h2>💬 评论区常客</h2><span class="hint">给你的朋友圈评论最多</span></div>
          ${renderMiniRank(s.top_commenters, '评')}
        </div>

        <div class="st-panel" style="--i:3">
          <div class="st-panel-head"><h2>📣 朋友圈刷屏榜</h2><span class="hint">今年发圈最勤快的好友</span></div>
          ${renderMiniRank(s.top_posters, '条')}
        </div>

        <div class="st-panel" style="--i:4">
          <div class="st-panel-head"><h2>朋友圈月度节奏</h2><span class="hint">1 月 ~ 12 月动态分布</span></div>
          ${monthBars(snsMonths)}
        </div>
      </div>`;
  } else {
    snsHtml = `<div class="st-panel"><div class="st-panel-head"><h2>🌅 ${year} 年度朋友圈足迹</h2></div>
      <div class="st-empty">该账号尚未解密朋友圈数据库 sns.db，解密后刷新即可查看朋友圈年度报告。</div></div>`;
  }

  body.innerHTML = `
    <section class="an-hero">
      <div class="an-hero-main">
        <div class="an-eyebrow">✨ ${year} 年度微信记忆报告</div>
        <h1 class="an-persona-title">${esc(p.title || `${year} 年度报告`)}</h1>
        <p class="an-persona-sub">${esc(p.subtitle || '')}</p>
        <div class="an-tags">${(p.tags || []).map(t => `<span class="an-tag">${esc(t)}</span>`).join('')}</div>
      </div>
      <div class="an-hero-owner">
        ${avaHtml(rep.account, rep.owner_name, 'an-owner-ava')}
        <div class="an-owner-name">${esc(rep.owner_name || rep.account)}</div>
        <div class="an-owner-year">${year}.01.01 — ${year}.12.31</div>
      </div>
    </section>

    <div class="st-cards">
      <div class="st-card" style="--i:0">
        <div class="k">年度消息总量 ${yoyHtml}</div>
        <div class="v">${nf(c.total)}</div>
        <div class="s">活跃日均 ${nf(c.per_active_day)} 条${c.prev_year_total ? ` · 去年 ${nf(c.prev_year_total)}` : ''}</div>
      </div>
      <div class="st-card" style="--i:1">
        <div class="k">年度活跃天数</div>
        <div class="v">${nf(c.active_days)} 天</div>
        <div class="s">占本年已过天数的 ${attendPct}%</div>
      </div>
      <div class="st-card" style="--i:2">
        <div class="k">最长连续聊天</div>
        <div class="v">${nf(streak.days || 0)} 天</div>
        <div class="s">${streak.start ? `${esc(streak.start.slice(5))} 至 ${esc(streak.end.slice(5))}` : '—'}</div>
      </div>
      <div class="st-card" style="--i:3">
        <div class="k">年度互动会话</div>
        <div class="v">${nf(c.chat_count)}</div>
        <div class="s">其中私聊好友 ${nf(c.private_chat_count)} 位</div>
      </div>
    </div>

    <div class="an-highlights">
      <div class="an-hl" style="--i:0">
        <div class="an-hl-k">🏆 年度话痨之日</div>
        <div class="an-hl-v">${busiest.date ? esc(busiest.date) : '—'}</div>
        <div class="an-hl-desc">${busiest.count
          ? `这一天一共收发了 <b>${nf(busiest.count)}</b> 条消息${busiest.top_contact ? `，聊得最多的是 <b>${esc(busiest.top_contact.name)}</b>（${nf(busiest.top_contact.count)} 条）` : ''}。`
          : '该年份暂无聊天记录。'}</div>
      </div>
      <div class="an-hl" style="--i:1">
        <div class="an-hl-k">💚 年度头号密友</div>
        ${top1 ? `
          <div class="an-hl-person">
            ${avaHtml(top1.wxid, top1.name, 'an-mini-ava')}
            <div style="min-width:0">
              <div class="an-hl-v" style="font-size:19px">${esc(top1.name)}</div>
              <div class="an-hl-desc">全年 <b>${nf(top1.count)}</b> 条（占私聊 ${top1.share}%），陪伴 <b>${nf(top1.active_days)}</b> 天，单日最高 ${nf(top1.peak_day_count)} 条。</div>
            </div>
          </div>` : '<div class="an-hl-v">—</div><div class="an-hl-desc">该年份暂无私聊数据。</div>'}
      </div>
      <div class="an-hl" style="--i:2">
        <div class="an-hl-k">🌙 深夜熬夜指数（00:00–05:00）</div>
        <div class="an-hl-v">${nf(late.count || 0)} 条</div>
        <div class="an-hl-desc">${c.total
          ? `占全年消息的 <b>${late.ratio || 0}%</b>${late.peak_day ? `；最晚/最热熬夜日在 <b>${esc(late.peak_day)}</b>（凌晨 ${nf(late.peak_day_count)} 条）` : ''}。`
          : '—'}</div>
      </div>
    </div>

    <div class="st-panel st-full" style="--i:1">
      <div class="st-panel-head">
        <h2>📅 ${year} 全年聊天热力日历</h2>
        <span class="hint">${c.busiest_month ? `最热闹：${esc(c.busiest_month.label)}（${nf(c.busiest_month.count)} 条）` : ''}${c.quietest_month && c.quietest_month.month !== c.busiest_month?.month ? ` · 最安静：${esc(c.quietest_month.label)}` : ''}</span>
      </div>
      ${renderHeatmap(year, c.heatmap)}
    </div>

    <div class="st-grid">
      <div class="st-panel st-full" style="--i:2">
        <div class="st-panel-head">
          <h2>${year} 年 12 个月聊天节奏</h2>
          <span class="hint">绿柱 = 全年峰值月份</span>
        </div>
        ${monthBars(c.by_month || [])}
      </div>

      <div class="st-panel" style="--i:3">
        <div class="st-panel-head">
          <h2>年度消息类型分布</h2>
          <span class="hint">${(c.type_groups || []).length} 类</span>
        </div>
        ${(c.type_groups || []).length ? donut(c.type_groups) : '<div class="st-empty">暂无数据</div>'}
      </div>

      <div class="st-panel" style="--i:4">
        <div class="st-panel-head">
          <h2>星期与周末分布</h2>
          <span class="hint">周末占比 ${c.weekend_ratio || 0}%</span>
        </div>
        ${weekdayBars(c.by_weekday || [0, 0, 0, 0, 0, 0, 0])}
      </div>

      <div class="st-panel st-full" style="--i:5">
        <div class="st-panel-head">
          <h2>24 小时聊天作息钟</h2>
          <span class="hint">峰值 ${String(c.peak_hour || 0).padStart(2, '0')}:00</span>
        </div>
        ${hourBars(c.by_hour || new Array(24).fill(0))}
      </div>

      <div class="st-panel st-full" style="--i:6">
        <div class="st-panel-head">
          <h2>💚 ${year} 年度私聊亲密榜</h2>
          <span class="hint">Top ${(c.top_contacts || []).length} · 仅统计私聊</span>
        </div>
        ${renderAnnualContacts(c.top_contacts)}
      </div>
    </div>

    ${snsHtml}
  `;

  startAnimations();
  const meta = el('st-meta');
  if (meta) {
    meta.textContent = `${year} 年度 · 统计于 ${SX.timeStr((rep.generated_at || Date.now() / 1000) * 1000)}`;
  }
}

function exportAnnualHtml(rep) {
  if (!rep) { toast('请先加载年度报告', true); return; }
  if (rep.wrapped) {
    exportWrappedAnnualHtml(rep);
    return;
  }
  const c = rep.chat || {};
  const s = rep.sns || {};
  const p = rep.persona || {};
  const year = rep.year;
  const topRows = (c.top_contacts || []).slice(0, 10).map((r, i) => `
    <tr><td>${i + 1}</td><td><b>${esc(r.name)}</b></td><td>${nf(r.active_days)} 天</td>
    <td>${nf(r.peak_day_count)}</td><td><b>${nf(r.count)}</b> (${r.share}%)</td></tr>`).join('');
  const snsPosts = (s.top_posts || []).map(pt => `
    <div class="post"><div class="dim">${esc(pt.date)}</div><div>${esc(pt.text)}</div>
    <div class="meta">❤️ ${nf(pt.likes)} 赞 · 💬 ${nf(pt.comments)} 评</div></div>`).join('');
  const hmSvg = renderHeatmap(year, c.heatmap);
  const monSvg = monthBars(c.by_month || []);

  const html = `<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${year} 微信年度报告 · ${esc(rep.owner_name || rep.account)}</title>
<style>
  :root{--bg:#f6f6f4;--card:#fff;--card-alt:#f7f8f6;--line:#e4e6e1;--line-soft:#eff1ed;--line-strong:#cfd4cb;--text:#1b1f1a;--muted:#667063;--accent:#07c160;--accent-fg:#059148;--accent-soft:#e8f8ef;--accent-line:#b6ebd0}
  *{box-sizing:border-box}body{margin:0;padding:28px 16px;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
  .wrap{max-width:920px;margin:0 auto;display:flex;flex-direction:column;gap:18px}
  .hero{background:radial-gradient(500px 220px at 90% 0,rgba(7,193,96,.15),transparent 70%),var(--card);border:1px solid var(--accent-line);border-radius:16px;padding:26px}
  .badge{display:inline-block;padding:3px 12px;border-radius:999px;background:var(--accent-soft);color:var(--accent-fg);font-size:12px;font-weight:700}
  h1{margin:10px 0 6px;font-size:28px}h2{margin:0 0 12px;font-size:16px}.dim{color:var(--muted);font-size:12.5px}
  .tags{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.tag{padding:4px 11px;border-radius:999px;border:1px solid var(--line);font-size:12px;background:#fff}
  .grid4{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px}
  .k{font-size:12px;color:var(--muted);font-weight:700}.v{font-size:26px;font-weight:800;margin:6px 0 2px}
  table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:8px 10px;border-bottom:1px solid var(--line-soft);text-align:left}th{color:var(--muted);font-size:12px}
  .st-chart{width:100%;display:block}.st-chart text{fill:var(--muted);font-family:inherit}.st-chart .axis{stroke:var(--line-strong)}.st-chart .grid{stroke:var(--line-soft);stroke-dasharray:2 3}.st-chart .bar{fill:var(--accent)}.st-chart .bar-dim{fill:var(--line-strong)}
  .an-hm-wrap{overflow-x:auto}.an-hm-svg{width:100%;min-width:640px}.an-hm-cell{rx:2.5;ry:2.5}.an-hm-lv0{fill:#eef1ec}.an-hm-lv1{fill:#bcecd0}.an-hm-lv2{fill:#76d99e}.an-hm-lv3{fill:#2cc973}.an-hm-lv4{fill:#07c160}
  .an-hm-foot{display:flex;justify-content:space-between;margin-top:8px;font-size:12px;color:var(--muted)}.an-hm-swatch{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 1px}
  .posts{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}.post{background:var(--card-alt);border:1px solid var(--line);border-radius:10px;padding:12px}.meta{color:var(--accent-fg);font-weight:700;font-size:12px;margin-top:6px}
</style></head><body><div class="wrap">
  <div class="hero">
    <span class="badge">✨ ${year} 微信年度记忆 · ${esc(rep.owner_name || rep.account)}</span>
    <h1>${esc(p.title || `${year} 年度报告`)}</h1>
    <div class="dim">${esc(p.subtitle || '')}</div>
    <div class="tags">${(p.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('')}</div>
  </div>
  <div class="grid4">
    <div class="card"><div class="k">年度消息总量</div><div class="v">${nf(c.total)}</div><div class="dim">活跃日均 ${nf(c.per_active_day)} 条</div></div>
    <div class="card"><div class="k">活跃天数</div><div class="v">${nf(c.active_days)} 天</div><div class="dim">最长连聊 ${nf((c.longest_streak || {}).days || 0)} 天</div></div>
    <div class="card"><div class="k">年度话痨日</div><div class="v" style="font-size:20px">${esc((c.busiest_day || {}).date || '—')}</div><div class="dim">当日 ${nf((c.busiest_day || {}).count || 0)} 条</div></div>
    <div class="card"><div class="k">深夜消息 (0–5点)</div><div class="v">${nf((c.late_night || {}).count || 0)}</div><div class="dim">占比 ${(c.late_night || {}).ratio || 0}%</div></div>
  </div>
  <div class="card"><h2>📅 ${year} 全年聊天热力日历</h2>${hmSvg}</div>
  <div class="card"><h2>📊 ${year} 12 个月聊天节奏</h2>${monSvg}</div>
  <div class="card"><h2>💚 年度私聊亲密榜 Top 10</h2><table><thead><tr><th>#</th><th>好友</th><th>陪伴天数</th><th>单日最高</th><th>全年消息</th></tr></thead><tbody>${topRows || '<tr><td colspan="5">暂无数据</td></tr>'}</tbody></table></div>
  ${s.available ? `<div class="card"><h2>🌅 ${year} 年度朋友圈成绩单</h2>
    <div class="dim" style="margin-bottom:10px">本人发布 <b>${nf(s.my_posts)}</b> 条（配图 ${nf(s.my_images)} 张 · 视频 ${nf(s.my_videos)} 条）· 获赞 ${nf(s.my_likes_received)} · 获评 ${nf(s.my_comments_received)} · 刷圈 ${nf(s.timeline_total)} 条</div>
    ${snsPosts ? `<div class="posts">${snsPosts}</div>` : ''}
  </div>` : ''}
  <div class="dim" style="text-align:center">由本地 stories-in-wx 生成 · 全程离线不上传隐私</div>
</div></body></html>`;

  const blob = new Blob([html], { type: 'text/html;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `微信年度报告_${year}.html`;
  a.click();
  URL.revokeObjectURL(a.href);
  toast(`已导出 ${year} 年度报告 HTML`);
}

function updateYearButton() {
  const lbl = el('st-year-label');
  const y = selectedYear || new Date().getFullYear();
  if (lbl) lbl.textContent = `${y} 年`;
}

function closeYearMenu() {
  yearMenuOpen = false;
  el('st-year-menu')?.classList.add('hidden');
  el('st-year-btn')?.setAttribute('aria-expanded', 'false');
}

function renderYearMenu() {
  const menu = el('st-year-menu');
  if (!menu) return;
  if (yearsLoading) {
    menu.innerHTML = '<div class="st-year-menu-msg">正在加载可选年份…</div>';
    return;
  }
  if (!yearList.length) {
    menu.innerHTML = '<div class="st-year-menu-msg">暂无其他年份数据</div>';
    return;
  }
  menu.innerHTML = yearList.map(y => {
    const active = y.year === selectedYear;
    const detail = y.chat_total
      ? `${nf(y.chat_total)} 条消息`
      : (y.sns_total ? `${nf(y.sns_total)} 条动态` : '');
    return `<button type="button" role="option" aria-selected="${active}" ` +
      `class="st-year-opt${active ? ' on' : ''}" data-year="${y.year}">` +
      `<span class="yr">${y.year} 年${active ? ' ✓' : ''}</span>` +
      `<span class="sub">${esc(detail)}</span>` +
      `</button>`;
  }).join('');
  menu.querySelectorAll('.st-year-opt').forEach(btn => {
    btn.addEventListener('click', () => {
      const y = Number(btn.dataset.year);
      closeYearMenu();
      if (y === selectedYear && lastAnnual) return;
      selectedYear = y;
      updateYearButton();
      loadAnnual(false);
    });
  });
}

async function loadAnnualYears(force) {
  if (yearsLoading) return;
  yearsLoading = true;
  renderYearMenu();
  try {
    const qs = new URLSearchParams({ account });
    if (force) qs.set('refresh', '1');
    const d = await fetchJSON(`/api/stats/annual/years?${qs}`);
    if (gone()) return;
    yearList = d.years || [];
    if (!selectedYear || !yearList.some(x => x.year === selectedYear)) {
      selectedYear = d.default_year || (yearList[0] && yearList[0].year) || new Date().getFullYear();
    }
    updateYearButton();
  } catch (e) {
    if (!gone()) {
      const menu = el('st-year-menu');
      if (menu) menu.innerHTML = `<div class="st-year-menu-msg">加载年份失败：${esc(e.message)}</div>`;
    }
    return;
  } finally {
    yearsLoading = false;
  }
  if (!gone()) renderYearMenu();
}

async function toggleYearMenu() {
  if (yearMenuOpen) {
    closeYearMenu();
    return;
  }
  yearMenuOpen = true;
  el('st-year-menu')?.classList.remove('hidden');
  el('st-year-btn')?.setAttribute('aria-expanded', 'true');
  if (!yearList.length) {
    await loadAnnualYears(false);
  } else {
    renderYearMenu();
  }
}

async function loadAnnual(force) {
  if (!account) return;
  if (busy) {
    pendingLoad = Math.max(pendingLoad, force ? 2 : 1);
    return;
  }
  busy = true;
  const rf = el('st-refresh');
  if (rf) rf.disabled = true;
  const body = el('st-body');
  if (force || !lastAnnual) {
    setEmpty(false);
    if (body) body.innerHTML = `<div class="st-loading">${force ? '正在重新生成年度报告…' : '正在生成年度报告…'}</div>`;
  } else {
    const m = el('st-meta');
    if (m) m.textContent = '正在切换年份…';
  }
  try {
    // 强制重新生成时清空年份列表缓存，下次展开下拉时自动重新获取最新年份
    if (force) yearList = [];
    // 首屏不主动全量拉取所有年份，直接请求默认最新年份（或当前选定年份）
    const qs = new URLSearchParams({ account });
    if (selectedYear) qs.set('year', String(selectedYear));
    if (force) qs.set('refresh', '1');
    const rep = await fetchJSON(`/api/stats/annual?${qs}`);
    if (gone()) return;
    lastAnnual = rep;
    selectedYear = rep.year;
    updateYearButton();
    if (yearMenuOpen) renderYearMenu();
    setEmpty(false);
    renderAnnual(rep);
  } catch (e) {
    if (gone()) return;
    if (lastAnnual) {
      setEmpty(true, `<div class="st-err">年度报告加载失败：${esc(e.message)}（下方为上次结果）</div>`);
    } else {
      if (body) body.innerHTML = '';
      setEmpty(true, `<div class="st-err">年度报告加载失败：${esc(e.message)}</div>
        <div class="st-retry"><button class="btn" id="st-retry" type="button">重试</button></div>`);
      el('st-retry')?.addEventListener('click', () => loadAnnual(true));
    }
  } finally {
    busy = false;
    if (rf) rf.disabled = false;
    if (pendingLoad) {
      const f = pendingLoad > 1;
      pendingLoad = 0;
      if (viewMode === 'annual') loadAnnual(f);
      else load(f);
    }
  }
}

function syncModeUI() {
  const isAnnual = viewMode === 'annual';
  el('st-tab-annual')?.classList.toggle('on', isAnnual);
  el('st-tab-annual')?.setAttribute('aria-selected', String(isAnnual));
  el('st-tab-overview')?.classList.toggle('on', !isAnnual);
  el('st-tab-overview')?.setAttribute('aria-selected', String(!isAnnual));
  el('st-year-wrap')?.classList.toggle('hidden', !isAnnual);
  el('st-range-wrap')?.classList.toggle('hidden', isAnnual);
  el('st-export-images')?.classList.toggle('hidden', !isAnnual);
  el('st-export-annual')?.classList.toggle('hidden', !isAnnual);
  const rf = el('st-refresh');
  if (rf) rf.textContent = isAnnual ? '重新生成' : '重新统计';
}

/** 自定义范围：范围下拉切到「自定义日期」时显示两个自绘日期框 */
function syncCustomVisible() {
  const on = rangeDrop ? rangeDrop.value === 'custom' : false;
  const box = el('st-custom');
  if (!box) return false;
  box.classList.toggle('hidden', !on);
  if (on) {
    const today = new Date();
    if (endPick && !endPick.value) endPick.value = dateStr(today);
    if (startPick && !startPick.value) {
      const d = new Date(today.getTime());
      d.setMonth(d.getMonth() - 1);
      startPick.value = dateStr(d);
    }
  }
  return on;
}

async function init() {
  account = getAccount();
  lastData = null;
  lastAnnual = null;
  yearList = [];
  selectedYear = null;
  if (!account) {
    setEmpty(true, '还没有解密产物。<br><br><button class="btn btn-primary" id="st-go-guide" type="button">去添加账号</button>');
    el('st-go-guide')?.addEventListener('click', () => window.__sxOnboarding?.open('add'));
    return;
  }

  rangeDrop = createDropdown({
    options: [
      { value: 'all', label: '全部时间' },
      { value: '12', label: '最近 12 个月' },
      { value: '6', label: '最近 6 个月' },
      { value: '3', label: '最近 3 个月' },
      { value: '1', label: '最近 1 个月' },
      { value: 'custom', label: '自定义日期' },
    ],
    value: 'all',
    label: '时间范围',
  });
  el('st-range').appendChild(rangeDrop.el);
  startPick = createDatePicker({ placeholder: '开始日期', label: '开始日期' });
  el('st-start').appendChild(startPick.el);
  endPick = createDatePicker({ placeholder: '结束日期', label: '结束日期' });
  el('st-end').appendChild(endPick.el);

  const rf = el('st-refresh');
  if (rf) rf.disabled = true;
  const body = el('st-body');
  try {
    el('st-year-btn')?.addEventListener('click', (ev) => {
      ev.stopPropagation();
      toggleYearMenu();
    });
    _yearDocClick = (ev) => {
      if (!yearMenuOpen) return;
      if (ev.target.closest('#st-year-wrap')) return;
      closeYearMenu();
    };
    _yearKeyDown = (ev) => {
      if (ev.key === 'Escape' && yearMenuOpen) closeYearMenu();
    };
    document.addEventListener('click', _yearDocClick);
    document.addEventListener('keydown', _yearKeyDown);

    el('st-tab-annual')?.addEventListener('click', () => {
      if (viewMode === 'annual') return;
      viewMode = 'annual';
      syncModeUI();
      if (lastAnnual) { setEmpty(false); renderAnnual(lastAnnual); }
      else loadAnnual(false);
    });
    el('st-tab-overview')?.addEventListener('click', () => {
      if (viewMode === 'overview') return;
      closeYearMenu();
      unmountWrappedAnnual();
      viewMode = 'overview';
      syncModeUI();
      syncCustomVisible();
      if (lastData) { setEmpty(false); render(lastData); }
      else load(false);
    });
    el('st-export-images')?.addEventListener('click', () => {
      if (!lastAnnual || !lastAnnual.wrapped) {
        toast('请先等待年度报告加载完成', true);
        return;
      }
      exportWrappedAnnualImagesZip(lastAnnual, { privacy: getWrappedPrivacyState() });
    });
    el('st-export-annual')?.addEventListener('click', () => exportAnnualHtml(lastAnnual));

    rangeDrop.onChange = () => {
      syncCustomVisible();
      load(false);
    };
    startPick.onChange = () => load(false);
    endPick.onChange = () => load(false);

    if (rf) rf.addEventListener('click', () => {
      if (viewMode === 'annual') loadAnnual(true);
      else load(true);
    });

    updateYearButton();
    syncModeUI();
    syncCustomVisible();
    if (viewMode === 'annual') await loadAnnual(false);
    else await load(false);
  } catch (e) {
    if (gone()) return;
    if (body) body.innerHTML = '';
    setEmpty(true, `<div class="st-err">加载失败：${esc(e.message)}</div>`);
  } finally {
    if (rf) rf.disabled = false;
  }
}

function destroy() {
  closeYearMenu();
  if (_yearDocClick) {
    document.removeEventListener('click', _yearDocClick);
    _yearDocClick = null;
  }
  if (_yearKeyDown) {
    document.removeEventListener('keydown', _yearKeyDown);
    _yearKeyDown = null;
  }
  unmountWrappedAnnual();
}

export { init, destroy };
