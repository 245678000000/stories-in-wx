/* 微信支付监控与消费账本页面逻辑 */
const { esc, fetchJSON, getAccount, toast } = window.SX;

function el(id) { return document.getElementById(id); }
function gone() { return !document.getElementById('pay-root'); }
function fm(n) {
  const v = Number(n) || 0;
  return '¥' + v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function nf(n) { return (Number(n) || 0).toLocaleString('zh-CN'); }

let account = null;
let lastData = null;
let rangeMode = 'month';
let customStart = '';
let customEnd = '';
let filterCat = 'all';
let filterDir = 'all';
let filterQ = '';
let includeTransfers = true;
let privacyOn = false;
let searchTimer = null;
let editingTx = null;
let editingCat = 'other';
let livePollTimer = null;
let lastSyncRev = -1;
let onFocusHandler = null;

function setEmpty(show, html = '') {
  const e = el('pay-empty');
  const c = el('pay-content');
  if (e) {
    e.classList.toggle('hidden', !show);
    e.innerHTML = html;
  }
  if (c) c.classList.toggle('hidden', show);
}

/* ── 顶部 4 张核心实时监控 KPI ─────────────────────────────── */
function renderKpis(d) {
  const k = d.kpis || {};
  const td = k.today || {};
  const mo = k.month || {};
  const yr = k.year || {};
  const sel = k.selected || {};
  const b = d.budget || {};

  const budgetBar = (limit, spent, pct, warn, over, label) => {
    if (!limit || limit <= 0) return '';
    const cls = over ? 'over' : (warn ? 'warn' : '');
    const w = Math.min(100, Math.max(0, pct));
    const statusTxt = over
      ? `已超${label}预算 (${pct}%)`
      : (warn ? `接近${label}预算 (${pct}%)` : `占${label}预算 ${pct}%（限额 ${fm(limit)}）`);
    return `<div class="pay-budget-bar"><div class="pay-budget-fill ${cls}" style="width:${w}%"></div></div>
      <div class="pay-budget-txt ${cls}">${esc(statusTxt)}</div>`;
  };

  const box = el('pay-kpis');
  if (!box) return;
  box.innerHTML = `
    <div class="pay-kpi accent">
      <div class="pay-kpi-top"><span>今日消费</span><span>${nf(td.count)} 笔</span></div>
      <div class="pay-kpi-val pay-priv">${fm(td.net_expense)}</div>
      <div class="pay-kpi-sub">
        <span>${td.refund > 0 ? `已扣退款 ${fm(td.refund)}` : (td.income > 0 ? `今日入账 ${fm(td.income)}` : '实时同步自动更新')}</span>
      </div>
      ${budgetBar(b.daily_limit, b.today_spent, b.today_pct, b.today_warn, b.today_over, '日')}
    </div>

    <div class="pay-kpi">
      <div class="pay-kpi-top"><span>本月消费</span><span>${nf(mo.count)} 笔</span></div>
      <div class="pay-kpi-val pay-priv">${fm(mo.net_expense)}</div>
      <div class="pay-kpi-sub">
        <span>日均 <b class="pay-priv">${fm(mo.avg_per_day)}</b></span>
        <span>${mo.income > 0 ? `入账 <b class="pay-priv">${fm(mo.income)}</b>` : ''}</span>
      </div>
      ${budgetBar(b.monthly_limit, b.month_spent, b.month_pct, b.month_warn, b.month_over, '月')}
    </div>

    <div class="pay-kpi">
      <div class="pay-kpi-top"><span>${yr.year || new Date().getFullYear()} 全年消费</span><span>${nf(yr.count)} 笔</span></div>
      <div class="pay-kpi-val pay-priv">${fm(yr.net_expense)}</div>
      <div class="pay-kpi-sub">
        <span>${yr.refund > 0 ? `商户退款 ${fm(yr.refund)}` : '净消费总额'}</span>
        <span>${yr.income > 0 ? `全年入账 <b class="pay-priv">${fm(yr.income)}</b>` : ''}</span>
      </div>
    </div>

    <div class="pay-kpi">
      <div class="pay-kpi-top"><span>${esc(d.range_label || '当前区间')}收支</span><span>笔均 ${fm(sel.avg_per_tx)}</span></div>
      <div class="pay-kpi-val money-green pay-priv">+${fm(sel.income)}</div>
      <div class="pay-kpi-sub">
        <span>收入 ${nf(sel.income_count)} 笔</span>
        <span>${sel.refund > 0 ? `退款 ${fm(sel.refund)}` : (sel.withdraw > 0 ? `提现 ${fm(sel.withdraw)} (不计消费)` : '无退款')}</span>
      </div>
    </div>
  `;
}

/* ── 时间范围按钮栏 ───────────────────────────────────────── */
function renderRanges(d) {
  const wrap = el('pay-ranges');
  if (!wrap) return;
  const curY = new Date().getFullYear();
  const baseOpts = [
    ['today', '今天'],
    ['week', '本周'],
    ['month', '本月'],
    ['last_month', '上月'],
    ['year', '今年'],
  ];
  // 附带往年快捷切换按钮（如 2025 年）
  (d.years || []).forEach(y => {
    if (y !== curY) baseOpts.push([String(y), `${y} 年`]);
  });
  baseOpts.push(['all', '全部'], ['custom', '自定义']);

  wrap.innerHTML = baseOpts.map(([k, lbl]) => `
    <button type="button" class="pay-range-btn${rangeMode === k ? ' on' : ''}" data-range="${esc(k)}">${esc(lbl)}</button>
  `).join('');

  wrap.querySelectorAll('.pay-range-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.range;
      if (k === rangeMode) return;
      rangeMode = k;
      el('pay-custom')?.classList.toggle('hidden', rangeMode !== 'custom');
      if (rangeMode === 'custom') {
        const todayStr = new Date().toISOString().slice(0, 10);
        const startEl = el('pay-start');
        const endEl = el('pay-end');
        if (endEl && !endEl.value) endEl.value = customEnd || todayStr;
        if (startEl && !startEl.value) {
          const d0 = new Date();
          d0.setDate(1);
          startEl.value = customStart || d0.toISOString().slice(0, 10);
        }
        return;
      }
      loadOverview(false);
    });
  });

  const trChk = el('pay-inc-tr');
  if (trChk) trChk.checked = !!d.include_transfers;
  includeTransfers = !!d.include_transfers;
}

/* ── 用途占比环形图 ───────────────────────────────────────── */
function renderDonut(d) {
  const box = el('pay-donut-box');
  if (!box) return;
  const cats = d.by_category || [];
  if (!cats.length) {
    box.innerHTML = '<div style="padding:28px 0;text-align:center;color:var(--muted);font-size:13px">该区间暂无消费支出</div>';
    return;
  }
  const total = cats.reduce((s, c) => s + (Number(c.amount) || 0), 0) || 1;
  const totalCnt = cats.reduce((s, c) => s + (Number(c.count) || 0), 0);
  const size = 160, cx = 80, cy = 80, r = 58, sw = 20;
  const C = 2 * Math.PI * r;
  let offset = 0;

  const arcs = cats.map(c => {
    const frac = (Number(c.amount) || 0) / total;
    const len = Math.max(1.2, frac * C - 1.5);
    const active = filterCat === c.id;
    const seg = `<circle class="pay-arc" data-cat="${esc(c.id)}" cx="${cx}" cy="${cy}" r="${r}" fill="none"
      stroke="${esc(c.color)}" stroke-width="${active ? sw + 4 : sw}"
      stroke-dasharray="${len.toFixed(2)} ${C.toFixed(2)}"
      stroke-dashoffset="${(-offset).toFixed(2)}"
      transform="rotate(-90 ${cx} ${cy})">
      <title>${esc(c.label)}：${fm(c.amount)} (${c.share}%)</title></circle>`;
    offset += frac * C;
    return seg;
  }).join('');

  const topCat = cats[0];
  const center = `
    <circle cx="${cx}" cy="${cy}" r="${r - sw / 2 - 2}" fill="var(--card)"></circle>
    <text x="${cx}" y="${cy - 8}" text-anchor="middle" style="font-size:10.5px;fill:var(--muted)">头号用途</text>
    <text x="${cx}" y="${cy + 10}" text-anchor="middle" style="font-size:13.5px;font-weight:800;fill:var(--text)">${esc(topCat.label)}</text>
    <text x="${cx}" y="${cy + 26}" text-anchor="middle" style="font-size:11px;font-weight:700;fill:${esc(topCat.color)}">${topCat.share}%</text>
  `;

  const legend = cats.map(c => `
    <div class="pay-leg-row${filterCat === c.id ? ' on' : ''}" data-cat="${esc(c.id)}" title="点击筛选「${esc(c.label)}」明细">
      <span class="pay-leg-dot" style="background:${esc(c.color)}"></span>
      <div class="pay-leg-main">
        <span class="pay-leg-nm">${esc(c.icon)} ${esc(c.label)}</span>
        <span class="pay-leg-cnt">${nf(c.count)} 笔</span>
      </div>
      <div class="pay-leg-right">
        <span class="pay-leg-amt pay-priv">${fm(c.amount)}</span>
        <span class="pay-leg-pct">${c.share}%</span>
      </div>
    </div>
  `).join('');

  box.innerHTML = `<div class="pay-donut-wrap">
    <div class="pay-donut-top">
      <svg class="pay-donut-svg" viewBox="0 0 ${size} ${size}">${arcs}${center}</svg>
      <div class="pay-donut-summary">
        <div class="pay-ds-item"><span>区间总支出</span><b class="pay-priv">${fm(total)}</b></div>
        <div class="pay-ds-item"><span>涉及消费类目</span><b>${cats.length} 类 · ${nf(totalCnt)} 笔</b></div>
        <div class="pay-ds-item"><span>头号支出占比</span><b style="color:${esc(topCat.color)}">${esc(topCat.icon)} ${esc(topCat.label)} ${topCat.share}%</b></div>
      </div>
    </div>
    <div class="pay-cat-legend">${legend}</div>
  </div>`;

  box.querySelectorAll('[data-cat]').forEach(node => {
    node.addEventListener('click', () => {
      const cid = node.dataset.cat;
      filterCat = (filterCat === cid) ? 'all' : cid;
      const sel = el('pay-cat-sel');
      if (sel) sel.value = filterCat;
      loadOverview(false);
    });
  });
}

/* ── 消费趋势柱图 ─────────────────────────────────────────── */
function renderTrend(d) {
  const box = el('pay-trend-box');
  const titleEl = el('pay-trend-title');
  const hintEl = el('pay-trend-hint');
  const maxBar = el('pay-max-bar');
  if (!box) return;

  const pts = d.trend || [];
  const unitName = d.trend_unit === 'hour' ? '24 小时消费分布' : (d.trend_unit === 'month' ? '月度消费趋势' : '每日消费趋势');
  if (titleEl) titleEl.textContent = unitName;

  const maxVal = Math.max(...pts.map(p => Number(p.amount) || 0), 0);
  if (hintEl) {
    const peak = pts.find(p => Number(p.amount) === maxVal && maxVal > 0);
    hintEl.textContent = peak ? `峰值 ${peak.label} · ${fm(peak.amount)}` : '暂无支出峰值';
  }

  if (!pts.length || maxVal <= 0) {
    box.innerHTML = '<div style="padding:36px 0;text-align:center;color:var(--muted);font-size:13px">当前区间暂无消费趋势数据</div>';
  } else {
    const W = 540, H = 220, padL = 48, padR = 12, padT = 18, padB = 30;
    const iw = W - padL - padR, ih = H - padT - padB;
    const step = iw / pts.length;
    const bw = Math.max(5, Math.min(28, step * 0.6));
    const every = Math.max(1, Math.ceil(pts.length / 8));

    let grid = '';
    for (let i = 0; i <= 3; i++) {
      const v = maxVal * i / 3;
      const y = padT + ih - (v / maxVal) * ih;
      grid += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--line-soft,#edf0ed)" stroke-dasharray="2 3"/>`;
      const lbl = v >= 1000 ? `${(v / 1000).toFixed(1)}k` : `${Math.round(v)}`;
      grid += `<text x="${padL - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="10.5">${lbl}</text>`;
    }

    const bars = pts.map((p, i) => {
      const v = Number(p.amount) || 0;
      const h = v > 0 ? Math.max(6, (v / maxVal) * ih) : 0;
      const x = padL + i * step + (step - bw) / 2;
      const y = padT + ih - h;
      const isPeak = v === maxVal;
      const xLbl = (i % every === 0 || i === pts.length - 1)
        ? `<text x="${(padL + i * step + step / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="var(--muted)" font-size="10.5">${esc(p.label)}</text>`
        : '';
      return `${h > 0 ? `<rect class="pay-bar${isPeak ? ' peak' : ''}" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="3.5"><title>${esc(p.label)}：${fm(v)}</title></rect>` : ''}${xLbl}`;
    }).join('');

    box.innerHTML = `<svg class="pay-trend-svg" viewBox="0 0 ${W} ${H}">${grid}<line x1="${padL}" y1="${padT + ih}" x2="${W - padR}" y2="${padT + ih}" stroke="var(--line)"/>${bars}</svg>`;
  }

  if (maxBar) {
    const mx = d.max_single;
    if (mx) {
      maxBar.classList.remove('hidden');
      maxBar.innerHTML = `
        <span class="pay-max-bar-left" title="${esc(mx.merchant)} · ${esc(mx.date)}">🔥 <b>最大单笔</b>：<span class="pay-priv">${esc(mx.merchant)}</span> · ${esc(mx.category_label)} · ${esc(mx.date.slice(0, 10))}</span>
        <b class="pay-priv" style="color:#d97706;white-space:nowrap;flex:none">${fm(mx.amount)}</b>
      `;
    } else {
      maxBar.classList.add('hidden');
    }
  }
}

/* ── Top 商户 & 支付方式 ──────────────────────────────────── */
function renderMerchantsAndMethods(d) {
  const mBox = el('pay-merchants-box');
  const pBox = el('pay-methods-box');
  const srcHint = el('pay-src-hint');

  if (srcHint) {
    const srcs = (d.meta || {}).sources || {};
    const parts = [];
    if (srcs.wechat_pay) parts.push(`支付凭证 ${nf(srcs.wechat_pay)}`);
    if (srcs.transfer) parts.push(`转账 ${nf(srcs.transfer)}`);
    if (srcs.official_bill || srcs.redpacket) parts.push(`官方账单补录 ${nf((srcs.official_bill || 0) + (srcs.redpacket || 0))}`);
    srcHint.textContent = parts.join(' · ') || '纯本地只读';
  }

  if (mBox) {
    const list = (d.top_merchants || []).slice(0, 10);
    if (!list.length) {
      mBox.innerHTML = '<div style="padding:20px 0;text-align:center;color:var(--muted);font-size:12.5px">暂无商户消费排行</div>';
    } else {
      const maxA = Math.max(...list.map(x => Number(x.amount) || 0), 1);
      mBox.innerHTML = `<div class="pay-rank-list">${list.map((m, i) => `
        <div class="pay-rank-row" data-merch="${esc(m.merchant)}" title="点击筛选「${esc(m.merchant)}」的全部账单">
          <span class="pay-rank-idx">${String(i + 1).padStart(2, '0')}</span>
          <div class="pay-rank-main">
            <div class="pay-rank-nm pay-priv">${esc(m.merchant)}</div>
            <div class="pay-rank-meta">${esc(m.category_icon)} ${esc(m.category_label)} · ${nf(m.count)} 笔 · 笔均 ${fm(m.avg)}</div>
          </div>
          <div class="pay-rank-track"><div class="pay-rank-fill" style="width:${Math.max(4, Math.round(m.amount / maxA * 100))}%"></div></div>
          <span class="pay-rank-amt pay-priv">${fm(m.amount)}</span>
        </div>
      `).join('')}</div>`;
      mBox.querySelectorAll('[data-merch]').forEach(row => {
        row.addEventListener('click', () => {
          filterQ = row.dataset.merch || '';
          const sEl = el('pay-search');
          if (sEl) sEl.value = filterQ;
          loadOverview(false);
        });
      });
    }
  }

  if (pBox) {
    const methods = d.by_method || [];
    if (!methods.length) {
      pBox.innerHTML = '<div style="padding:14px 0;text-align:center;color:var(--muted);font-size:12.5px">暂无支付渠道分布</div>';
    } else {
      const maxM = Math.max(...methods.map(x => Number(x.amount) || 0), 1);
      pBox.innerHTML = `<div class="pay-method-list">${methods.map(m => `
        <div class="pay-method-row">
          <div style="min-width:0">
            <div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" class="pay-priv">${esc(m.method)}</div>
            <div style="font-size:11px;color:var(--muted)">${nf(m.count)} 笔 · 占 ${m.share}%</div>
          </div>
          <div class="pay-rank-track"><div class="pay-rank-fill" style="width:${Math.max(4, Math.round(m.amount / maxM * 100))}%;background:#0ea5e9"></div></div>
          <b class="pay-priv" style="font-variant-numeric:tabular-nums">${fm(m.amount)}</b>
        </div>
      `).join('')}</div>`;
    }
  }
}

/* ── 账单明细列表 ─────────────────────────────────────────── */
function renderTxList(d) {
  const listEl = el('pay-tx-list');
  const cntEl = el('pay-list-count');
  const tagEl = el('pay-active-filter');
  const catSel = el('pay-cat-sel');

  // 首次同步分类下拉项
  if (catSel && catSel.options.length <= 1 && (d.categories || []).length) {
    d.categories.forEach(c => {
      const opt = document.createElement('option');
      opt.value = c.id;
      opt.textContent = `${c.icon} ${c.label}`;
      catSel.appendChild(opt);
    });
    catSel.value = filterCat;
  }

  if (cntEl) cntEl.textContent = `${nf(d.total_matched)} 笔`;
  if (tagEl) {
    const tags = [];
    if (filterCat !== 'all') {
      const cm = (d.categories || []).find(x => x.id === filterCat);
      tags.push(`用途：${cm ? cm.label : filterCat}`);
    }
    if (filterQ) tags.push(`关键词：「${filterQ}」`);
    if (tags.length) {
      tagEl.classList.remove('hidden');
      tagEl.textContent = `${tags.join(' · ')} ×`;
    } else {
      tagEl.classList.add('hidden');
    }
  }

  if (!listEl) return;
  const items = d.items || [];
  if (!items.length) {
    listEl.innerHTML = '<div style="padding:32px 0;text-align:center;color:var(--muted);font-size:13px">当前筛选条件下暂无账单记录</div>';
    return;
  }

  const signOf = (dir) => (dir === 'expense' ? '-' : (dir === 'income' || dir === 'refund' ? '+' : ''));
  const dirLabel = { expense: '支出', income: '收入', refund: '退款', transfer_self: '内部流转' };

  listEl.innerHTML = items.map((it, idx) => {
    const subParts = [it.note || it.item_desc, it.pay_method, it.trade_type].filter(Boolean);
    const pillLabel = it.direction === 'expense'
      ? `${it.category_icon || '📦'} ${it.category_label || '其他'}`
      : (it.direction === 'refund' ? '↩️ 退款' : (it.direction === 'income' ? '💰 入账' : '🏦 提现'));
    const canEdit = it.direction === 'expense';
    return `<div class="pay-tx-row">
      <div>
        <button type="button" class="pay-cat-pill" data-tx-idx="${idx}" ${canEdit ? 'title="点击调整分类并记住商户规则"' : 'disabled style="cursor:default;opacity:.85"'}>${esc(pillLabel)}</button>
      </div>
      <div class="pay-tx-main">
        <div class="pay-tx-merchant pay-priv">${esc(it.merchant)}</div>
        <div class="pay-tx-sub pay-priv">${esc(subParts.join(' · ') || dirLabel[it.direction] || '')}</div>
      </div>
      <div class="pay-tx-time">${esc(it.time_text)}</div>
      <div class="pay-tx-amt ${esc(it.direction)} pay-priv">${signOf(it.direction)}${fm(it.amount)}</div>
    </div>`;
  }).join('');

  listEl.querySelectorAll('.pay-cat-pill[data-tx-idx]').forEach(btn => {
    btn.addEventListener('click', () => {
      const it = items[Number(btn.dataset.txIdx)];
      if (!it || it.direction !== 'expense') return;
      openCatModal(it);
    });
  });
}

/* ── 预算弹窗 & 改分类弹窗 ────────────────────────────────── */
function openBudgetModal() {
  const b = (lastData && lastData.budget) || {};
  el('pay-b-daily').value = b.daily_limit > 0 ? String(b.daily_limit) : '';
  el('pay-b-monthly').value = b.monthly_limit > 0 ? String(b.monthly_limit) : '';
  el('pay-b-ratio').value = String(b.warn_ratio || 80);
  el('pay-b-notify').checked = b.notify_enabled !== false;
  el('pay-budget-mask')?.classList.remove('hidden');
}

function closeBudgetModal() {
  el('pay-budget-mask')?.classList.add('hidden');
}

async function saveBudget() {
  const daily = Number(el('pay-b-daily').value || 0);
  const monthly = Number(el('pay-b-monthly').value || 0);
  const ratio = Number(el('pay-b-ratio').value || 80);
  const notify = !!el('pay-b-notify').checked;
  try {
    await fetchJSON('/api/pay/budget', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        account,
        daily_limit: Math.max(0, daily),
        monthly_limit: Math.max(0, monthly),
        warn_ratio: Math.max(50, Math.min(100, ratio)),
        notify_enabled: notify,
      }),
    });
    closeBudgetModal();
    toast('已保存消费预算与超支监控设置');
    loadOverview(false);
  } catch (e) {
    toast('保存失败：' + e.message, true);
  }
}

function openCatModal(tx) {
  editingTx = tx;
  editingCat = tx.category || 'other';
  const sum = el('pay-cm-summary');
  if (sum) {
    sum.innerHTML = `<b class="pay-priv">${esc(tx.merchant)}</b> · <span class="pay-priv">${fm(tx.amount)}</span>（${esc(tx.time_text)}）`;
  }
  const noteEl = el('pay-cm-note');
  if (noteEl) noteEl.value = tx.note || '';
  const isTransfer = tx.source === 'transfer';
  const remWrap = el('pay-cm-remember-wrap');
  const remChk = el('pay-cm-remember');
  if (remWrap) remWrap.classList.toggle('hidden', isTransfer);
  if (remChk) remChk.checked = !isTransfer;

  const grid = el('pay-cm-grid');
  const cats = (lastData && lastData.categories) || [];
  if (grid) {
    grid.innerHTML = cats.map(c => `
      <button type="button" class="pay-cat-opt${c.id === editingCat ? ' on' : ''}" data-cid="${esc(c.id)}">
        <span>${esc(c.icon)}</span><span>${esc(c.label)}</span>
      </button>
    `).join('');
    grid.querySelectorAll('.pay-cat-opt').forEach(btn => {
      btn.addEventListener('click', () => {
        editingCat = btn.dataset.cid;
        grid.querySelectorAll('.pay-cat-opt').forEach(b => b.classList.toggle('on', b.dataset.cid === editingCat));
      });
    });
  }
  el('pay-cat-mask')?.classList.remove('hidden');
}

function closeCatModal() {
  editingTx = null;
  el('pay-cat-mask')?.classList.add('hidden');
}

async function saveCategory() {
  if (!editingTx) return;
  const note = (el('pay-cm-note')?.value || '').trim();
  const remember = !!el('pay-cm-remember')?.checked && editingTx.source !== 'transfer';
  try {
    await fetchJSON('/api/pay/category', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        account,
        tx_id: editingTx.tx_id,
        category: editingCat,
        merchant: editingTx.merchant,
        apply_to_merchant: remember,
        note,
      }),
    });
    closeCatModal();
    toast(remember ? '已修改分类并记住该商户默认规则' : '已修改该笔交易分类');
    loadOverview(false);
  } catch (e) {
    toast('修改分类失败：' + e.message, true);
  }
}

/* ── 官方账单上传导入 & CSV 导出 ──────────────────────────── */
async function handleBillUpload(file) {
  if (!file || !account) return;
  const fd = new FormData();
  fd.append('account', account);
  fd.append('file', file);
  toast('正在解析并去重导入微信官方账单…');
  try {
    const resp = await fetch('/api/pay/import', { method: 'POST', body: fd });
    const res = await resp.json();
    if (!resp.ok || !res.ok) throw new Error(res.error || `HTTP ${resp.status}`);
    toast(`导入完成：新增 ${res.inserted} 笔（自动去重 ${res.duplicates} 笔）`);
    loadOverview(true);
  } catch (e) {
    toast('导入失败：' + e.message, true);
  }
}

function exportCsv() {
  if (!account) return;
  const qs = new URLSearchParams({
    account,
    range: rangeMode,
    category: filterCat,
    direction: filterDir,
    q: filterQ,
    format: 'csv',
  });
  if (rangeMode === 'custom') {
    qs.set('start', customStart);
    qs.set('end', customEnd);
  }
  const a = document.createElement('a');
  a.href = `/api/pay/export?${qs}`;
  a.download = '';
  a.click();
  toast('正在下载消费账单 CSV');
}

/* ── 主数据加载与渲染 ─────────────────────────────────────── */
async function loadOverview(force = false) {
  if (!account) return;
  const qs = new URLSearchParams({
    account,
    range: rangeMode,
    category: filterCat,
    direction: filterDir,
    q: filterQ,
    include_transfers: includeTransfers ? '1' : '0',
    limit: '300',
  });
  if (rangeMode === 'custom') {
    qs.set('start', customStart);
    qs.set('end', customEnd);
  }
  if (force) qs.set('refresh', '1');

  const btnRf = el('pay-btn-refresh');
  if (btnRf) btnRf.disabled = true;
  try {
    const d = await fetchJSON(`/api/pay/overview?${qs}`);
    if (gone()) return;
    lastData = d;
    setEmpty(false);

    const metaEl = el('pay-meta');
    if (metaEl) {
      const m = d.meta || {};
      metaEl.textContent = m.total_all
        ? `已收录 ${nf(m.total_all)} 笔流水（${m.earliest_date || '—'} ~ ${m.latest_date || '—'}）· 实时自动同步`
        : '暂未检测到支付凭证，可点右上角「导入官方账单」补录';
    }
    const insEl = el('pay-insight');
    if (insEl) {
      insEl.innerHTML = `💡 <span class="pay-priv">${esc(d.insight || '')}</span>`;
    }

    renderKpis(d);
    renderRanges(d);
    renderDonut(d);
    renderTrend(d);
    renderMerchantsAndMethods(d);
    renderTxList(d);
  } catch (e) {
    if (!gone()) {
      setEmpty(true, `加载消费账本失败：${esc(e.message)}`);
    }
  } finally {
    if (btnRf && btnRf.isConnected) btnRf.disabled = false;
  }
}

async function init() {
  account = getAccount();
  lastData = null;
  filterCat = 'all';
  filterDir = 'all';
  filterQ = '';
  rangeMode = 'month';
  privacyOn = false;

  if (!account) {
    setEmpty(true, '还没有解密产物。<br><br><button class="btn btn-primary" id="pay-go-guide" type="button">去添加账号</button>');
    el('pay-go-guide')?.addEventListener('click', () => window.__sxOnboarding?.open('add'));
    return;
  }

  el('pay-btn-refresh')?.addEventListener('click', () => loadOverview(true));
  el('pay-btn-export')?.addEventListener('click', exportCsv);
  el('pay-btn-budget')?.addEventListener('click', openBudgetModal);
  el('pay-bm-close')?.addEventListener('click', closeBudgetModal);
  el('pay-bm-cancel')?.addEventListener('click', closeBudgetModal);
  el('pay-bm-save')?.addEventListener('click', saveBudget);
  el('pay-cm-close')?.addEventListener('click', closeCatModal);
  el('pay-cm-cancel')?.addEventListener('click', closeCatModal);
  el('pay-cm-save')?.addEventListener('click', saveCategory);

  el('pay-btn-priv')?.addEventListener('click', () => {
    privacyOn = !privacyOn;
    el('pay-root')?.classList.toggle('is-privacy', privacyOn);
    const b = el('pay-btn-priv');
    if (b) {
      b.classList.toggle('on', privacyOn);
      b.textContent = privacyOn ? '已打码' : '隐私打码';
    }
  });

  el('pay-btn-import')?.addEventListener('click', () => el('pay-import-file')?.click());
  el('pay-import-file')?.addEventListener('change', (ev) => {
    const f = ev.target.files && ev.target.files[0];
    ev.target.value = '';
    if (f) handleBillUpload(f);
  });

  el('pay-custom-go')?.addEventListener('click', () => {
    customStart = el('pay-start')?.value || '';
    customEnd = el('pay-end')?.value || '';
    if (!customStart || !customEnd) {
      toast('请先选择开始和结束日期', true);
      return;
    }
    loadOverview(false);
  });

  el('pay-inc-tr')?.addEventListener('change', async (ev) => {
    includeTransfers = !!ev.target.checked;
    try {
      await fetchJSON('/api/pay/budget', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ account, include_transfers: includeTransfers }),
      });
    } catch (_) { /* 静默 */ }
    loadOverview(false);
  });

  el('pay-dir-sel')?.addEventListener('change', (ev) => {
    filterDir = ev.target.value || 'all';
    loadOverview(false);
  });
  el('pay-cat-sel')?.addEventListener('change', (ev) => {
    filterCat = ev.target.value || 'all';
    loadOverview(false);
  });
  el('pay-search')?.addEventListener('input', (ev) => {
    filterQ = (ev.target.value || '').trim();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadOverview(false), 220);
  });
  el('pay-active-filter')?.addEventListener('click', () => {
    filterCat = 'all';
    filterQ = '';
    const cs = el('pay-cat-sel');
    const se = el('pay-search');
    if (cs) cs.value = 'all';
    if (se) se.value = '';
    loadOverview(false);
  });

  // 轻量跟随 live-sync 状态序号，手机付款同步到电脑后自动静默刷新消费看板
  lastSyncRev = -1;
  const pollLive = async () => {
    if (gone() || document.hidden) return;
    try {
      const st = await fetchJSON('/api/live-sync/status');
      if (gone() || !st) return;
      const rev = Number(st.rev || 0);
      if (lastSyncRev < 0) {
        lastSyncRev = rev;
      } else if (rev > lastSyncRev) {
        lastSyncRev = rev;
        loadOverview(false);
      }
    } catch (_) { /* 静默 */ }
  };
  pollLive();
  livePollTimer = setInterval(pollLive, 4000);
  onFocusHandler = () => {
    if (!gone()) {
      fetch('/api/live-sync/poke', { method: 'POST' }).catch(() => {});
      pollLive();
    }
  };
  window.addEventListener('focus', onFocusHandler);

  await loadOverview(false);
}

function destroy() {
  clearTimeout(searchTimer);
  if (livePollTimer) {
    clearInterval(livePollTimer);
    livePollTimer = null;
  }
  if (onFocusHandler) {
    window.removeEventListener('focus', onFocusHandler);
    onFocusHandler = null;
  }
}

export { init, destroy };
