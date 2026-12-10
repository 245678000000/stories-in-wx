/* 电影级八幕年度报告前端互动引擎（Wrapped Cinema Stage）
 *
 * 与 siwx/annual_wrapped.py 产出数据结构及 annual_wrapped.css 样式表严格配套：
 *   1. 年度序章：巨幅空心年份 + 滚动里程表数字 + 365 天交互热力图（拖动圈选区间 + 色阶过滤）
 *   2. 昼夜电台：动态天空色温 + 太阳/月亮弧线平移 + 繁星 + 24h 平滑山脉剪影 + 周一至周日切换 + 守夜人
 *   3. 敲字键盘 & 复古磁带：做旧热力机械键盘（悬停看单键次数）+ 名著字数对比 + 双卷轴磁带留言机
 *   4. 关系航线登机牌：深墨绿航站楼 + 头等舱绿色登机牌 + Top10 航线点击预览 + 谁先开口/回复速度跑道
 *   5. 相逢与告别：新增好友 & 最能聊新友 + 新增群聊 & 最活跃新群 + 我删的好友 + 删了我/拒收的好友
 *   6. 十二个月陪伴墙：网格软木板 + 12 张彩色胶带斜角拍立得卡 + 4 维能力条 + 年度总主演
 *   7. 年度词典 & 表情宇宙：宣纸双页《微信年度词典》交互翻页 + 3D 可点翻表情卡堆 + 146 小黄脸 + 沉睡回温
 *   8. 终章 Bento 典藏海报：苹果 Bento Grid 一屏总览 + 社交变迁摘要 + 7×24 蓝色作息矩阵 + 朋友圈独家成绩单
 *
 * 额外内置：右上角「一键隐私打码」「全屏影院模式」「离线独立 8 幕 HTML 年报导出」「9 张高清 PNG 图集 ZIP」。
 */

const CHAPTERS = [
  { id: 'intro',   short: '01 序章',       title: '年度序章' },
  { id: 'sky',     short: '02 昼夜',       title: '昼夜电台' },
  { id: 'typing',  short: '03 敲字与声波', title: '敲字键盘 & 磁带' },
  { id: 'airline', short: '04 关系航线',   title: '关系航线登机牌' },
  { id: 'social',  short: '05 相逢与告别', title: '相逢与告别' },
  { id: 'months',  short: '06 十二月陪伴', title: '十二个月陪伴墙' },
  { id: 'dict',    short: '07 词典与表情', title: '年度词典 & 表情宇宙' },
  { id: 'bento',   short: '08 终章海报',   title: '终章 Bento 典藏海报' },
];

const WD_SHORT = ['一', '二', '三', '四', '五', '六', '日'];
const WD_FULL = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const MONTH_ROT = [-2.2, 1.5, -1.3, 2.0, 1.4, -1.9, 1.8, -1.4, -2.1, 1.6, -1.2, 1.9];
const KBD_ROWS = [
  ['Q', 'W', 'E', 'R', 'T', 'Y', 'U', 'I', 'O', 'P'],
  ['A', 'S', 'D', 'F', 'G', 'H', 'J', 'K', 'L'],
  ['Z', 'X', 'C', 'V', 'B', 'N', 'M', 'ENTER'],
  ['SPACE'],
];

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function nf(n) { return (Number(n) || 0).toLocaleString('zh-CN'); }

let activeCleanup = null;
let activePrivacyState = false;
let exportingZip = false;

/** 卸载当前挂载的七幕舞台，清理全局键盘事件监听 */
export function unmountWrappedAnnual() {
  if (typeof activeCleanup === 'function') {
    try { activeCleanup(); } catch (_) { /* 忽略清理异常 */ }
    activeCleanup = null;
  }
}

/** 读取当前舞台的隐私打码开关状态，供顶栏导出图片集透传 */
export function getWrappedPrivacyState() {
  return !!activePrivacyState;
}

/* ── 公共视觉小部件 ───────────────────────────────────────── */

function avatarHtml(account, wxid, name, extraCls = '', offline = false) {
  const initial = ((name || wxid || '?').replace(/^wxid_/, '').trim()[0] || '?').toUpperCase();
  const img = (!offline && account && wxid)
    ? `<img src="/api/chat/avatar?account=${encodeURIComponent(account)}&username=${encodeURIComponent(wxid)}" alt="" loading="lazy" onerror="this.remove()">`
    : '';
  return `<span class="aw-ava aw-priv ${extraCls}"><span>${esc(initial)}</span>${img}</span>`;
}

function faceImgHtml(name, offline = false, sizePx = 28) {
  if (offline) {
    return `<span style="display:inline-flex;align-items:center;justify-content:center;width:${sizePx}px;height:${sizePx}px;border-radius:8px;background:#fef3c7;color:#92400e;font-size:${Math.max(10, Math.round(sizePx * 0.36))}px;font-weight:800">[${esc(name.slice(0, 2))}]</span>`;
  }
  const src = `/api/chat/face?name=${encodeURIComponent('[' + name + ']')}`;
  return `<img src="${src}" alt="[${esc(name)}]" title="[${esc(name)}]" loading="lazy" onerror="this.outerHTML='<span>[${esc(name)}]</span>'">`;
}

/** 滚动里程表数字（requestAnimationFrame 三次方缓动，切幕瞬间丝滑滚动） */
function animateOdometers(root) {
  if (!root) return;
  root.querySelectorAll('[data-odo]').forEach((node, idx) => {
    const target = Number(node.dataset.odo);
    if (!Number.isFinite(target) || target <= 0) return;
    const dec = Number(node.dataset.odoDec || 0);
    const suf = node.dataset.odoSuf || '';
    const dur = 760 + Math.min(idx * 55, 240);
    const fmt = (v) => (dec > 0
      ? v.toLocaleString('zh-CN', { minimumFractionDigits: dec, maximumFractionDigits: dec })
      : Math.round(v).toLocaleString('zh-CN')) + suf;
    node.textContent = fmt(0);
    let t0 = null;
    const tick = (ts) => {
      if (!node.isConnected) return;
      if (t0 === null) t0 = ts;
      const p = Math.min(1, (ts - t0) / dur);
      const ease = 1 - Math.pow(1 - p, 3);
      node.textContent = fmt(target * ease);
      if (p < 1) requestAnimationFrame(tick);
      else node.textContent = fmt(target);
    };
    requestAnimationFrame(tick);
  });
}

/* ── 365 天交互热力图构建（支持色阶过滤 + 拖动圈选日期区间） ── */

function buildHeatmapModel(year, pairs) {
  const map = new Map();
  const nonZero = [];
  for (const [d, c] of (pairs || [])) {
    map.set(d, c);
    if (c > 0) nonZero.push(c);
  }
  nonZero.sort((a, b) => a - b);
  const q = (p) => nonZero.length ? nonZero[Math.min(nonZero.length - 1, Math.floor(nonZero.length * p))] : 1;
  const t1 = Math.max(1, q(0.25));
  const t2 = Math.max(t1 + 1, q(0.55));
  const t3 = Math.max(t2 + 1, q(0.82));
  const lvOf = (c) => (!c ? 0 : c <= t1 ? 1 : c <= t2 ? 2 : c <= t3 ? 3 : 4);

  const jan1 = new Date(year, 0, 1);
  const dec31 = new Date(year, 11, 31);
  const startDow = (jan1.getDay() + 6) % 7;
  const days = [];
  const cur = new Date(year, 0, 1);
  let idx = 0;
  let maxCol = 0;
  while (cur <= dec31) {
    const col = Math.floor((startDow + idx) / 7);
    const row = (startDow + idx) % 7;
    if (col > maxCol) maxCol = col;
    const m = cur.getMonth();
    const ds = `${year}-${String(m + 1).padStart(2, '0')}-${String(cur.getDate()).padStart(2, '0')}`;
    const cnt = map.get(ds) || 0;
    days.push({ idx, col, row, month: m, date: ds, count: cnt, lv: lvOf(cnt) });
    cur.setDate(cur.getDate() + 1);
    idx += 1;
  }
  return { days, maxCol, activeCount: nonZero.length };
}

function renderInteractiveHeatmapSvg(year, model, compact = false) {
  const cell = compact ? 7 : 12;
  const gap = compact ? 2 : 3;
  const step = cell + gap;
  const padL = compact ? 2 : 28;
  const padT = compact ? 2 : 20;
  let rects = '';
  let months = '';
  let lastM = -1;
  for (const d of model.days) {
    const x = padL + d.col * step;
    const y = padT + d.row * step;
    if (!compact && d.month !== lastM) {
      lastM = d.month;
      months += `<text x="${x}" y="12" fill="#6b7c71" font-size="10">${d.month + 1}月</text>`;
    }
    rects += `<rect class="aw-hm-cell lv-${d.lv}" data-idx="${d.idx}" data-date="${d.date}" data-cnt="${d.count}" data-lv="${d.lv}" x="${x}" y="${y}" width="${cell}" height="${cell}" rx="${compact ? 1.5 : 2.5}"><title>${d.date}：${nf(d.count)} 条消息</title></rect>`;
  }
  const W = padL + (model.maxCol + 1) * step + 4;
  const H = padT + 7 * step + 4;
  const wLabels = compact ? '' : [['一', 0], ['三', 2], ['五', 4], ['日', 6]].map(([t, r]) =>
    `<text x="${padL - 8}" y="${padT + r * step + 9.5}" text-anchor="end" fill="#7a8a80" font-size="9.5">${t}</text>`
  ).join('');
  return `<svg class="${compact ? 'aw-hm-mini-svg' : 'aw-hm-svg'}" viewBox="0 0 ${W} ${H}" style="${compact ? 'width:100%;height:auto;display:block' : ''}">${months}${wLabels}${rects}</svg>`;
}

/* ── 7 幕独立场景渲染器 ───────────────────────────────────── */

function skyThemeForHour(hr) {
  if (hr >= 6 && hr <= 16) return 'theme-sky-day';
  if (hr >= 17 && hr <= 19) return 'theme-sky-dusk';
  return 'theme-sky-night';
}

/** 构造平滑的 24 小时山脉剪影 SVG path */
function mountainPath(hours, W, H, baseH, amp, phaseOffset = 0) {
  const max = Math.max(...hours, 1);
  const pts = [];
  for (let i = 0; i < 24; i++) {
    const x = (i / 23) * W;
    const v = hours[(i + phaseOffset + 24) % 24] / max;
    const y = baseH - v * amp;
    pts.push([x, y]);
  }
  let d = `M 0 ${H} L ${pts[0][0].toFixed(1)} ${pts[0][1].toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const [x0, y0] = pts[i];
    const [x1, y1] = pts[i + 1];
    const cx = ((x0 + x1) / 2).toFixed(1);
    d += ` Q ${x0.toFixed(1)} ${y0.toFixed(1)}, ${cx} ${((y0 + y1) / 2).toFixed(1)}`;
  }
  const last = pts[pts.length - 1];
  d += ` T ${last[0].toFixed(1)} ${last[1].toFixed(1)} L ${W} ${H} Z`;
  return d;
}

/** 生成静态可复现的夜间繁星 SVG */
function renderStarsSvg(W, H, visible) {
  if (!visible) return '';
  let out = '';
  for (let i = 0; i < 42; i++) {
    const x = ((i * 97 + 31) % 980) / 1000 * W;
    const y = ((i * 53 + 17) % 620) / 1000 * H;
    const r = (i % 3 === 0) ? 1.8 : 1.1;
    const op = (0.35 + (i % 5) * 0.14).toFixed(2);
    out += `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}" fill="#fff" opacity="${op}"/>`;
  }
  return out;
}

/** 第 1 幕：年度序章 */
function renderScene1(rep, state, offline) {
  const w = rep.wrapped || {};
  const ov = w.overview || {};
  const year = rep.year;
  const tc = ov.top_contact;
  const tg = ov.top_group;
  const tp = ov.top_phrase;
  const bd = ov.busiest_day || {};
  const st = ov.longest_streak || {};
  const hmModel = state.hmModel;

  return `<div class="aw-scene">
    <h2 class="aw-h1">你的 ${year} 年，被 <span class="aw-em">${nf(ov.total)}</span> 条消息温柔点亮</h2>
    <p class="aw-lead">
      这一年你主动发出 <b class="aw-em">${nf(ov.sent_total)}</b> 条、收到 <b>${nf(ov.recv_total)}</b> 条消息；
      共点亮 <b>${nf(ov.active_days)}</b> 个有聊天的日子，平均每个活跃日聊 <b>${ov.daily_avg || 0}</b> 条。
      ${ov.first_msg ? `年初第一条定格在 ${esc(ov.first_msg.time)}（<span class="aw-priv">${esc(ov.first_msg.chat_name)}</span>）` : ''}
      ${ov.last_msg ? `，最近一条停在 ${esc(ov.last_msg.time)}。` : ''}
    </p>

    <div class="aw-s1-grid">
      <div class="aw-big-num-box">
        <div class="aw-year-watermark">${year}</div>
        <div class="aw-big-num" data-odo="${ov.sent_total || 0}">${nf(ov.sent_total)}</div>
        <div class="aw-big-sub">条你发出的消息 · 日均发出 ${ov.sent_daily_avg || 0} 条</div>
        <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
          ${tg ? `<span class="aw-bento-pill">🏠 最热群聊：<span class="aw-priv">${esc(tg.name)}</span>（发 ${nf(tg.me_count)} 条）</span>` : ''}
          ${tp ? `<span class="aw-bento-pill">💬 年度口头禅：「<span class="aw-priv">${esc(tp.word)}</span>」× ${nf(tp.count)}</span>` : ''}
        </div>
      </div>

      <div class="aw-s1-facts">
        ${tc ? `<div class="aw-s1-highlight">
          ${avatarHtml(rep.account, tc.wxid, tc.name, 'round', offline)}
          <div class="aw-s1-hl-main">
            <div class="aw-s1-hl-label">年度最常联系 · 双向奔赴</div>
            <div class="aw-s1-hl-name aw-priv">${esc(tc.name)}</div>
            <div style="font-size:11.5px;color:#687a70;margin-top:2px">你发 ${nf(tc.sent)} 条 · TA 发 ${nf(tc.recv)} 条</div>
          </div>
          <div class="aw-s1-hl-num" data-odo="${tc.total || 0}">${nf(tc.total)}</div>
        </div>` : ''}

        <div class="aw-s1-kpis">
          <div class="aw-s1-kpi"><b data-odo="${ov.sent_people_count || 0}">${nf(ov.sent_people_count)}</b><span>聊过的会话</span></div>
          <div class="aw-s1-kpi"><b data-odo="${ov.active_days || 0}">${nf(ov.active_days)}</b><span>活跃天数</span></div>
          <div class="aw-s1-kpi"><b data-odo="${st.days || 0}" data-odo-suf=" 天">${nf(st.days || 0)} 天</b><span>最长连聊</span></div>
          <div class="aw-s1-kpi"><b data-odo="${ov.media_count || 0}">${nf(ov.media_count)}</b><span>图/视频</span></div>
          <div class="aw-s1-kpi"><b data-odo="${ov.sticker_count || 0}">${nf(ov.sticker_count)}</b><span>表情包</span></div>
        </div>

        ${bd.date ? `<div class="aw-s1-peak-line">
          <span>🔥 <b>最疯的一天</b>：${esc(bd.date)}（${esc(bd.weekday)}）单日狂聊 <b>${nf(bd.count)}</b> 条（平时的 ${bd.multiple} 倍）${bd.top_chat ? `，主角是 <b class="aw-priv">${esc(bd.top_chat.name)}</b>` : ''}</span>
          ${bd.first && bd.last ? `<span style="white-space:nowrap;font-size:11.5px;opacity:.82">${esc(bd.first.time)} → ${esc(bd.last.time)}</span>` : ''}
        </div>` : ''}
      </div>
    </div>

    <div class="aw-hm-card">
      <div class="aw-hm-scroll" id="aw-hm-wrap">${renderInteractiveHeatmapSvg(year, hmModel, false)}</div>
      <div class="aw-hm-foot">
        <span class="aw-hm-info" id="aw-hm-status">点亮 ${nf(hmModel.activeCount)} 天 · 按住鼠标在方格上拖动可圈选任意区间统计，点击右侧色块可按热度筛选</span>
        <span class="aw-hm-scale">
          少
          ${[0, 1, 2, 3, 4].map(lv => `<button type="button" class="aw-hm-lv-btn lv-${lv}${state.hmFilter === lv ? ' on' : ''}" data-lv="${lv}" style="background:${['#ebf2ed','#bcecd0','#69d697','#25bc67','#078f46'][lv]}" title="仅高亮第 ${lv} 级热度"></button>`).join('')}
          多
        </span>
      </div>
    </div>
  </div>`;
}

/** 第 2 幕：昼夜电台 */
function renderScene2(rep, state, offline) {
  const sc = (rep.wrapped || {}).schedule || {};
  const wd = state.skyDay; // -1 = 全年, 0..6 = 周一..周日
  const hours = wd < 0 ? (sc.by_hour || new Array(24).fill(0)) : ((sc.weekday_hours || [])[wd] || new Array(24).fill(0));
  const totalDay = hours.reduce((a, b) => a + b, 0);
  const peakHr = hours.indexOf(Math.max(...hours, 0));
  const peakCnt = hours[peakHr] || 0;
  const persona = sc.persona || {};
  const nc = sc.night_companion;
  const qh = sc.quietest_hour || { hour: 4, count: 0 };

  const W = 980, H = 220;
  // 天体（太阳/月亮）沿抛物线轨迹随峰值小时滑动
  const ratio = peakHr / 23;
  const cx = 110 + ratio * (W - 220);
  const cy = 128 - Math.sin(ratio * Math.PI) * 86;
  const isNight = peakHr < 6 || peakHr >= 20;
  const isDusk = peakHr >= 17 && peakHr < 20;

  const backMt = mountainPath(hours, W, H, 200, 118, 1);
  const frontMt = mountainPath(hours, W, H, 212, 92, 0);
  const mtFillBack = isNight ? 'rgba(13, 21, 44, .78)' : isDusk ? 'rgba(42, 30, 56, .58)' : 'rgba(28, 52, 90, .42)';
  const mtFillFront = isNight ? '#0a1020' : isDusk ? '#191926' : '#132036';

  // 峰值标点坐标
  const peakX = (peakHr / 23) * W;
  const peakY = 212 - (peakCnt / Math.max(...hours, 1)) * 92;

  return `<div class="aw-scene aw-sky-stage">
    <div class="aw-sky-top">
      <div>
        <div class="aw-sky-persona-k">24H 昼夜节律 · 你的时段人格</div>
        <div class="aw-sky-persona-t">${esc(persona.title || '全天候漫游者')}</div>
        <div style="font-size:13.5px;opacity:.86;max-width:460px;line-height:1.65">${esc(persona.subtitle || '')}</div>
      </div>

      <div class="aw-sky-clock">
        <div class="aw-sky-clock-big">${String(peakHr).padStart(2, '0')}:00</div>
        <div class="aw-sky-clock-sub">${wd < 0 ? '全年' : WD_FULL[wd]}峰值时段 · 共 ${nf(peakCnt)} 条（当日总计 ${nf(totalDay)} 条）</div>
        <div class="aw-wd-pills">
          <button type="button" class="aw-wd-btn${wd < 0 ? ' on' : ''}" data-wd="-1">全年</button>
          ${WD_SHORT.map((lbl, i) => `<button type="button" class="aw-wd-btn${wd === i ? ' on' : ''}" data-wd="${i}">${lbl}</button>`).join('')}
        </div>
      </div>
    </div>

    <div class="aw-sky-canvas">
      <svg class="aw-sky-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
        ${renderStarsSvg(W, H, isNight || isDusk)}
        <!-- 天体轨迹虚线 -->
        <path d="M 90 142 Q ${W / 2} 14 ${W - 90} 142" fill="none" stroke="rgba(255,255,255,.18)" stroke-dasharray="4 6" stroke-width="1.2"/>
        ${isNight
          ? `<g class="aw-celestial">
               <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="26" fill="rgba(255,244,200,.14)"/>
               <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="15" fill="#fff7d6"/>
               <circle cx="${(cx + 6).toFixed(1)}" cy="${(cy - 4).toFixed(1)}" r="13" fill="#17213a"/>
             </g>`
          : `<g class="aw-celestial">
               <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="34" fill="${isDusk ? 'rgba(255,190,130,.22)' : 'rgba(255,246,204,.24)'}"/>
               <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="17" fill="${isDusk ? '#ffd099' : '#fff7cf'}"/>
             </g>`}
        <!-- 双层山脉剪影（按 24 小时消息分布实时起伏） -->
        <path d="${backMt}" fill="${mtFillBack}"/>
        <path d="${frontMt}" fill="${mtFillFront}"/>
        <circle cx="${peakX.toFixed(1)}" cy="${Math.max(24, peakY).toFixed(1)}" r="4.5" fill="#36e287" stroke="#fff" stroke-width="1.5"/>
        <text x="${Math.min(W - 60, Math.max(60, peakX)).toFixed(1)}" y="${Math.max(18, peakY - 12).toFixed(1)}" text-anchor="middle" fill="#fff" font-size="11.5" font-weight="700">峰值 ${String(peakHr).padStart(2, '0')}:00</text>
        ${[0, 4, 8, 12, 16, 20, 23].map(h =>
          `<text x="${((h / 23) * (W - 36) + 18).toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="rgba(255,255,255,.46)" font-size="10">${String(h).padStart(2, '0')}:00</text>`
        ).join('')}
      </svg>
    </div>

    <div class="aw-sky-bottom">
      <div>
        <div class="aw-sky-metric-k">🌙 深夜消息（00:00–05:59）</div>
        <div class="aw-sky-metric-v">${nf(sc.late_night_count)} 条</div>
        <div class="aw-sky-metric-s">占全年 ${sc.late_night_ratio || 0}% · 晚间+深夜合计 ${sc.night_ratio || 0}%</div>
      </div>

      <div>
        <div class="aw-sky-metric-k">🌌 凌晨守夜人</div>
        ${nc ? `<div class="aw-night-card">
          ${avatarHtml(rep.account, nc.wxid, nc.name, 'round', offline)}
          <div style="min-width:0">
            <div style="font-size:14px;font-weight:800;color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" class="aw-priv">${esc(nc.name)}</div>
            <div class="aw-sky-metric-s">陪你熬夜 ${nf(nc.total)} 条（占凌晨 ${nc.share_pct}%）</div>
            ${nc.latest_time ? `<div class="aw-sky-metric-s aw-priv" style="opacity:.82" title="${esc(nc.latest_text || '')}">最晚 ${esc(nc.latest_time)}</div>` : ''}
          </div>
        </div>` : '<div class="aw-sky-metric-v">早睡乖宝宝</div><div class="aw-sky-metric-s">凌晨几乎没有熬夜聊天</div>'}
      </div>

      <div>
        <div class="aw-sky-metric-k">📅 工作日 vs 周末日均</div>
        <div class="aw-sky-metric-v">${nf(sc.workday_avg)} / ${nf(sc.weekend_avg)}</div>
        <div class="aw-sky-metric-s">最热闹星期：${esc(sc.peak_weekday_cn || '—')} · 比值 ${sc.workday_weekend_ratio || 1}×</div>
      </div>

      <div>
        <div class="aw-sky-metric-k">🤫 全天最安静的一小时</div>
        <div class="aw-sky-metric-v">${String(qh.hour || 0).padStart(2, '0')}:00 – ${String((qh.hour || 0) + 1).padStart(2, '0')}:00</div>
        <div class="aw-sky-metric-s">一整年仅 ${nf(qh.count)} 条，手机终于能歇会儿</div>
      </div>
    </div>
  </div>`;
}

/** 第 3 幕：敲字机械键盘 & 复古磁带留言机 */
function renderScene3(rep, state) {
  const tp = (rep.wrapped || {}).typing || {};
  const meta = tp.metaphor || {};
  const kcounts = tp.key_counts || {};
  const vc = tp.voice_call || {};
  const letterVals = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('').map(k => kcounts[k] || 0);
  const maxKey = Math.max(...letterVals, 1);

  const wearCls = (k) => {
    if (k === 'SPACE') return 'space';
    if (k === 'ENTER') return 'wide';
    const r = (kcounts[k] || 0) / maxKey;
    if (r >= 0.78) return 'wear-4';
    if (r >= 0.52) return 'wear-3';
    if (r >= 0.28) return 'wear-2';
    if (r >= 0.1) return 'wear-1';
    return '';
  };

  const kbdRowsHtml = KBD_ROWS.map(row => `<div class="aw-kbd-row">${row.map(k => {
    const label = k === 'SPACE' ? 'SPACE · 空格' : k === 'ENTER' ? 'ENTER ↵' : k;
    const cnt = kcounts[k] || 0;
    return `<div class="aw-key ${wearCls(k)}" data-key="${k}" data-kcnt="${cnt}" title="${label}：约敲击 ${nf(cnt)} 次">${label}</div>`;
  }).join('')}</div>`).join('');

  return `<div class="aw-scene">
    <h2 class="aw-h1">指尖落下的字，与留在磁带里的声音</h2>
    <p class="aw-lead">
      这一年你亲手敲出 <b class="aw-em">${nf(tp.me_chars)}</b> 个字，折合键盘敲击约 <b>${nf(tp.total_keystrokes)}</b> 次；
      同时收到对方发来的 <b>${nf(tp.other_chars)}</b> 个字——两头加起来，就是一部只属于你的年度长篇小说。
    </p>

    <div class="aw-s3-layout">
      <div>
        <div class="aw-s3-hero-num" data-odo="${tp.me_chars || 0}" data-odo-suf=" 字">${nf(tp.me_chars)} 字</div>
        <div class="aw-s3-book-row">
          <div class="aw-book-obj">
            <div>你说过的话</div>
            <small>${rep.year} 典藏版</small>
          </div>
          <div style="font-size:13px;line-height:1.75;color:#415046">
            <div>厚度相当于 <b>${esc(meta.book_title || '一本手记')}</b>（${esc(meta.book_author || '')}）</div>
            <div>印成 A4 纸约 <b>${nf(meta.a4_pages)}</b> 页，叠起来有 <b>${meta.a4_height_cm || 0} cm</b> 高</div>
          </div>
        </div>

        <div class="aw-kbd-shell">
          <div class="aw-kbd-bar">
            <span id="aw-kbd-hint">悬停任意键帽查看敲击磨损热度（越深棕越常被按到）</span>
            <b id="aw-kbd-val">${nf(tp.total_keystrokes)} 次敲击</b>
          </div>
          <div class="aw-kbd-rows" id="aw-kbd-rows">${kbdRowsHtml}</div>
          <div class="aw-top-keys">
            <span style="font-size:11px;color:#6c756d;margin-right:auto">磨损最深 Top 3：</span>
            ${(tp.top_keys || []).map((t, i) => `
              <span class="aw-top-key-chip">#${i + 1} <b>${esc(t.key)}</b> ${nf(t.count)} 次</span>
            `).join('')}
          </div>
        </div>
      </div>

      <div class="aw-tape-machine">
        <div class="aw-tape-brand">
          <span>WX-TAPE 90 · AUTO REVERSE</span>
          <span>STEREO</span>
        </div>
        <div class="aw-tape-led">
          <div class="aw-tape-led-top">
            <span style="font-size:11px;opacity:.75">CALL TIMER</span>
            <span class="aw-tape-led-hms">${esc(vc.call_dur_hms || '0:00:00')}</span>
          </div>
          <div class="aw-tape-led-sub">
            全年音视频通话 ${nf(vc.call_total)} 次 · 视频 ${nf(vc.call_video)} / 语音 ${nf(vc.call_audio)}
          </div>
        </div>

        <div class="aw-cassette-win">
          <div class="aw-reel"></div>
          <span style="font-size:10.5px;letter-spacing:1.2px;color:rgba(255,255,255,.55);font-weight:700">${rep.year} VOICE TAPE</span>
          <div class="aw-reel" style="animation-duration:5.2s"></div>
        </div>

        <div class="aw-tape-sides">
          <div class="aw-tape-side">
            <span>SIDE A · 你发出的语音</span>
            <b>${nf(vc.voice_sent_count)} 条</b>
            <span style="margin-top:2px">累计 ${esc(vc.voice_sent_text || '0 秒')}</span>
          </div>
          <div class="aw-tape-side">
            <span>SIDE B · 你听到的语音</span>
            <b>${nf(vc.voice_recv_count)} 条</b>
            <span style="margin-top:2px">累计 ${esc(vc.voice_recv_text || '0 秒')}</span>
          </div>
        </div>

        ${vc.longest_voice ? `<div style="font-size:11.5px;color:#556058;background:rgba(255,255,255,.55);border-radius:9px;padding:7px 10px">
          🎙️ 最长一条语音 <b>${vc.longest_voice.duration_sec} 秒</b>（${esc(vc.longest_voice.date)} · <span class="aw-priv">${esc(vc.longest_voice.who)}</span>）
        </div>` : ''}

        <div class="aw-tape-dials">
          <div class="aw-dial-key">
            <span>最常连线</span>
            <b class="aw-priv">${esc(vc.most_called ? vc.most_called.name : '—')}</b>
            <small>${vc.most_called ? `${nf(vc.most_called.count)} 通` : '暂无'}</small>
          </div>
          <div class="aw-dial-key">
            <span>最常说给 TA</span>
            <b class="aw-priv">${esc(vc.most_voice_to ? vc.most_voice_to.name : '—')}</b>
            <small>${vc.most_voice_to ? `${nf(vc.most_voice_to.count)} 条` : '暂无'}</small>
          </div>
          <div class="aw-dial-key">
            <span>最常听 TA 说</span>
            <b class="aw-priv">${esc(vc.most_voice_from ? vc.most_voice_from.name : '—')}</b>
            <small>${vc.most_voice_from ? `${nf(vc.most_voice_from.count)} 条` : '暂无'}</small>
          </div>
        </div>
      </div>
    </div>
  </div>`;
}

/** 第 4 幕：深墨绿关系航线登机牌（WX AIR） */
function renderScene4(rep, state, offline) {
  const air = (rep.wrapped || {}).airline || {};
  const bp = air.boarding_pass;
  const routes = air.top_routes || [];
  const init = air.initiator || {};
  const rs = air.reply_speed || {};

  // 若用户在右侧榜单点了某条航线，左侧登机牌实时预览该航线！
  const selIdx = state.routeIdx || 0;
  const selRoute = routes[selIdx] || null;
  const isFirst = selIdx === 0 && bp;
  const passName = isFirst ? bp.name : (selRoute ? selRoute.name : '—');
  const passWxid = isFirst ? bp.wxid : (selRoute ? selRoute.wxid : '');
  const passSent = isFirst ? bp.sent : (selRoute ? selRoute.sent : 0);
  const passRecv = isFirst ? bp.recv : (selRoute ? selRoute.recv : 0);
  const passTot = isFirst ? bp.total : (selRoute ? selRoute.total : 0);
  const passFlight = isFirst ? bp.flight_no : `WX-${2000 + selIdx * 107}`;
  const passGate = isFirst ? bp.gate : `R-${String(selIdx + 1).padStart(2, '0')}`;
  const passStreak = isFirst ? `${bp.streak_days} 天` : `Top ${selIdx + 1}`;
  const passAvg = isFirst ? bp.avg_reply_text : `${passTot ? Math.round(passSent / passTot * 100) : 50}% 主动`;

  return `<div class="aw-scene">
    <h2 class="aw-h1">WX AIR · ${rep.year} 年度关系航站楼</h2>
    <p class="aw-lead">
      这一年你在微信里开通了 <b class="aw-em">${nf(air.route_count)}</b> 条私聊航线，累计完成 <b>${nf(air.total_replies)}</b> 次有效往返回复。
      点击右侧任意一条航线，可切换左侧登机牌预览。
    </p>

    <div class="aw-air-grid">
      <div class="aw-pass">
        <div class="aw-pass-head">
          <span>✈ WX AIR · BOARDING PASS</span>
          <span class="aw-pass-badge">${selIdx === 0 ? 'FIRST CLASS · 头等舱' : `ROUTE #${selIdx + 1}`}</span>
        </div>
        <div class="aw-pass-route">
          <div class="aw-pass-city aw-priv">${esc(rep.owner_name || '我')}</div>
          <div class="aw-pass-plane">✈</div>
          <div class="aw-pass-city aw-priv" style="text-align:right">${esc(passName)}</div>
        </div>
        <div class="aw-pass-cells">
          <div class="aw-pass-cell"><span>FLIGHT 航班</span><b>${esc(passFlight)}</b></div>
          <div class="aw-pass-cell"><span>GATE 高峰口</span><b>${esc(passGate)}</b></div>
          <div class="aw-pass-cell"><span>${isFirst ? 'STREAK 连聊' : 'RANK 排名'}</span><b>${esc(passStreak)}</b></div>
          <div class="aw-pass-cell"><span>OUTBOUND 出港</span><b>${nf(passSent)}</b></div>
          <div class="aw-pass-cell"><span>INBOUND 进港</span><b>${nf(passRecv)}</b></div>
          <div class="aw-pass-cell"><span>${isFirst ? 'AVG REPLY 均响' : 'RATIO 占比'}</span><b>${esc(passAvg)}</b></div>
        </div>
        <div class="aw-pass-foot">
          <div class="aw-pass-note">
            ${isFirst
              ? `总里程 <b>${nf(passTot)}</b> 条 · 往返 ${nf(bp.turns)} 轮<br>最快秒回 ${esc(bp.fastest_text)} · 最长等待 ${esc(bp.slowest_text)}`
              : `全年双向航程共 <b>${nf(passTot)}</b> 条（出港 ${nf(passSent)} / 进港 ${nf(passRecv)}）`}
          </div>
          <div class="aw-pass-stamp">VERIFIED ${rep.year}</div>
        </div>
        ${passWxid ? `<div style="position:absolute;right:18px;top:52px;opacity:.14;pointer-events:none">${avatarHtml(rep.account, passWxid, passName, 'round', offline)}</div>` : ''}
      </div>

      <div class="aw-board-panel">
        <div class="aw-board-h">
          <span>年度航线总榜 TOP ${routes.length}</span>
          <span>出港 / 进港 / 总航程</span>
        </div>
        ${routes.length ? routes.map((r, i) => `
          <div class="aw-route-row" data-ridx="${i}" style="cursor:pointer;${i === selIdx ? 'background:rgba(7,193,96,.16);border-radius:8px;' : ''}">
            <span class="aw-route-idx">${String(i + 1).padStart(2, '0')}</span>
            <span class="aw-route-nm aw-priv">${esc(r.name)}</span>
            <span class="aw-route-out">↑ ${nf(r.sent)}</span>
            <span class="aw-route-in">↓ ${nf(r.recv)}</span>
            <span class="aw-route-tot">${nf(r.total)}</span>
          </div>
        `).join('') : '<div style="padding:28px 0;text-align:center;opacity:.6">暂无私聊航线记录</div>'}
      </div>
    </div>

    <div class="aw-runways">
      <div class="aw-runway-box">
        <div style="display:flex;justify-content:space-between;font-size:12px">
          <span style="color:#4ae390;font-weight:700">RWY 05L · 谁先开口</span>
          <span>共 ${nf(init.total_sessions)} 轮新对话</span>
        </div>
        <div class="aw-runway-track"><div class="aw-runway-fill" style="width:${init.me_first_pct || 50}%"></div></div>
        <div style="display:flex;justify-content:space-between;font-size:11.5px;opacity:.82">
          <span>我先开口 <b>${init.me_first_pct || 50}%</b>（${nf(init.me_first)} 次）</span>
          <span>对方先开 <b>${(100 - (init.me_first_pct || 50)).toFixed(1)}%</b>（${nf(init.other_first)} 次）</span>
        </div>
        ${init.mutual_best ? `<div style="margin-top:6px;font-size:11.5px;color:#a5e6c2">⚖️ 最势均力敌：<b class="aw-priv">${esc(init.mutual_best.name)}</b>（你 ${nf(init.mutual_best.me)} : TA ${nf(init.mutual_best.other)}）</div>` : ''}
      </div>

      <div class="aw-runway-box">
        <div style="display:flex;justify-content:space-between;font-size:12px">
          <span style="color:#f1c360;font-weight:700">RWY 05R · 回复速度塔台</span>
          <span>中位 P50：<b style="color:#fff">${esc(rs.p50_text || '—')}</b> · P90：${esc(rs.p90_text || '—')}</span>
        </div>
        <div style="margin-top:10px;display:flex;gap:12px;flex-wrap:wrap;font-size:11.5px;opacity:.86">
          ${rs.fastest ? `<span>⚡ 最快秒回：<b class="aw-priv">${esc(rs.fastest.name)}</b>（${esc(rs.fastest.text)}）</span>` : ''}
          ${rs.slowest ? `<span>🐢 最久接话：<b class="aw-priv">${esc(rs.slowest.name)}</b>（${esc(rs.slowest.text)}）</span>` : ''}
        </div>
      </div>
    </div>
  </div>`;
}

/** 第 5 幕：相逢与告别（年度社交版图变迁） */
function renderSceneSocial(rep, offline) {
  const sc = (rep.wrapped || {}).social_changes || {};
  const nfData = sc.new_friends || {};
  const ngData = sc.new_groups || {};
  const dmData = sc.deleted_by_me || {};
  const dpData = sc.deleted_by_peer || {};
  const year = rep.year;

  const nfCnt = Number(nfData.count || 0);
  const nfReadd = Number(nfData.readded_count || 0);
  const nfTop = nfData.top_chat || null;
  const nfRest = (nfData.top_list || []).slice(1, 4);

  const ngCnt = Number(ngData.count || 0);
  const ngJoined = Number(ngData.joined_count || 0);
  const ngCreated = Number(ngData.created_count || 0);
  const ngTop = ngData.top_chat || null;
  const ngRest = (ngData.top_list || []).slice(1, 4);
  const ngLively = ngData.most_lively || null;

  const dmCnt = Number(dmData.count || 0);
  const dmTracked = Number(dmData.tracked_count || 0);
  const dmInferred = Number(dmData.inferred_count || 0);
  const dmItems = dmData.items || [];

  const dpCnt = Number(dpData.count || 0);
  const dpActive = Number(dpData.active_count || 0);
  const dpRec = Number(dpData.recovered_count || 0);
  const dpItems = dpData.items || [];

  const dmSubParts = [];
  if (dmTracked > 0) dmSubParts.push(`实时追踪 ${nf(dmTracked)} 位`);
  if (dmInferred > 0) dmSubParts.push(`当年最后联络后移除 ${nf(dmInferred)} 位`);
  const dmSubText = dmSubParts.length ? dmSubParts.join(' · ') : '基于通讯录变动与当年私聊记录';

  const dpSubParts = [];
  if (dpActive > 0) dpSubParts.push(`${nf(dpActive)} 位至今仍单向`);
  if (dpRec > 0) dpSubParts.push(`${nf(dpRec)} 位后来已重逢`);
  const dpSubText = dpSubParts.length ? dpSubParts.join(' · ') : '基于私聊朋友验证与拒收系统提示';

  return `<div class="aw-scene">
    <h2 class="aw-h1">这一年的相逢与告别</h2>
    <p class="aw-lead">
      ${year} 年，你在微信里新结识了 <b class="aw-em">${nf(nfCnt)}</b> 位朋友、加入了 <b class="aw-em">${nf(ngCnt)}</b> 个新群聊；
      ${dmCnt > 0 ? `在人海里挥别了 <b>${nf(dmCnt)}</b> 位好友` : '没有主动删掉过好友'}，${dpCnt > 0 ? `也经历了 <b>${nf(dpCnt)}</b> 次被对方单向删除或拒收的瞬间。` : '且全年未触发过被好友单向删除或拒收。'}
    </p>

    <div class="aw-soc-grid">
      <!-- 1. 新增好友 & 最能聊新友 -->
      <div class="aw-soc-card add-friend">
        <div class="aw-soc-head">
          <div>
            <div class="aw-soc-title">✨ 今年新增好友</div>
            <div class="aw-soc-sub">${nfReadd > 0 ? `另含 ${nf(nfReadd)} 位老友重逢重加` : '基于加好友系统提示与已通过好友申请'}</div>
          </div>
          <div class="aw-soc-num"><span data-odo="${nfCnt}">${nf(nfCnt)}</span><small>位</small></div>
        </div>

        ${nfTop ? `<div class="aw-soc-champ">
          ${avatarHtml(rep.account, nfTop.wxid, nfTop.name, 'round', offline)}
          <div class="aw-soc-champ-main">
            <div class="aw-soc-champ-k">🏆 新增好友聊得最多</div>
            <div class="aw-soc-champ-name aw-priv">${esc(nfTop.name)}</div>
            <div class="aw-soc-champ-meta">${nfTop.met_date ? `${esc(nfTop.met_date)} 相识 · ` : ''}发 ${nf(nfTop.sent)} · 收 ${nf(nfTop.recv)}${nfTop.active_days ? ` · ${nf(nfTop.active_days)} 天` : ''}</div>
          </div>
          <div class="aw-soc-champ-val">${nf(nfTop.total)}<small>条消息</small></div>
        </div>` : `<div class="aw-soc-empty">${nfCnt > 0 ? '今年新加的好友们都比较含蓄，暂未留下私聊对话。' : '今年暂无新增好友记录。'}</div>`}

        ${nfRest.length ? `<div class="aw-soc-rank">${nfRest.map((it, i) => `
          <div class="aw-soc-rrow">
            <span class="aw-soc-ridx">#${i + 2}</span>
            <span class="aw-soc-rnm aw-priv">${esc(it.name)}</span>
            <span class="aw-soc-rval">${it.met_date ? `${esc(it.met_date)} · ` : ''}<b>${nf(it.total)}</b> 条</span>
          </div>`).join('')}</div>` : ''}
      </div>

      <!-- 2. 新增群聊 & 最活跃新群 -->
      <div class="aw-soc-card add-group">
        <div class="aw-soc-head">
          <div>
            <div class="aw-soc-title">🏠 今年新增群聊</div>
            <div class="aw-soc-sub">受邀/扫码进群 ${nf(ngJoined)} 个${ngCreated > 0 ? ` · 你发起建群 ${nf(ngCreated)} 个` : ''}</div>
          </div>
          <div class="aw-soc-num"><span data-odo="${ngCnt}">${nf(ngCnt)}</span><small>个</small></div>
        </div>

        ${ngTop ? `<div class="aw-soc-champ">
          ${avatarHtml(rep.account, ngTop.wxid, ngTop.name, '', offline)}
          <div class="aw-soc-champ-main">
            <div class="aw-soc-champ-k">🔥 新增群聊聊得最多</div>
            <div class="aw-soc-champ-name aw-priv">${esc(ngTop.name)}</div>
            <div class="aw-soc-champ-meta">${ngTop.joined_date ? `${esc(ngTop.joined_date)} ${ngTop.how === 'created' ? '建群' : '入群'} · ` : ''}你发言 <b>${nf(ngTop.me_count)}</b> 条 · 群内共 ${nf(ngTop.total)} 条</div>
          </div>
          <div class="aw-soc-champ-val">${nf(ngTop.me_count > 0 ? ngTop.me_count : ngTop.total)}<small>${ngTop.me_count > 0 ? '条你发言' : '条群消息'}</small></div>
        </div>` : `<div class="aw-soc-empty">${ngCnt > 0 ? '今年新进的群聊目前还很安静。' : '今年暂无新增群聊记录。'}</div>`}

        ${ngRest.length ? `<div class="aw-soc-rank">${ngRest.map((it, i) => `
          <div class="aw-soc-rrow">
            <span class="aw-soc-ridx">#${i + 2}</span>
            <span class="aw-soc-rnm aw-priv">${esc(it.name)}</span>
            <span class="aw-soc-rval">我发 <b>${nf(it.me_count)}</b> · 共 ${nf(it.total)}</span>
          </div>`).join('')}</div>` : ''}

        ${ngLively ? `<div class="aw-soc-lively">📢 群内最热闹新群：<b class="aw-priv">${esc(ngLively.name)}</b>（累计 ${nf(ngLively.total)} 条消息）</div>` : ''}
      </div>

      <!-- 3. 今年我删的好友 -->
      <div class="aw-soc-card del-me">
        <div class="aw-soc-head">
          <div>
            <div class="aw-soc-title">🍂 今年我删的好友</div>
            <div class="aw-soc-sub">${esc(dmSubText)}</div>
          </div>
          <div class="aw-soc-num"><span data-odo="${dmCnt}">${nf(dmCnt)}</span><small>位</small></div>
        </div>

        ${dmItems.length ? `<div class="aw-soc-chips">${dmItems.slice(0, 8).map(it => `
          <span class="aw-soc-chip">
            <b class="aw-priv">${esc(it.name)}</b>
            <small>${esc(it.date || '')}${it.msg_count ? ` · ${nf(it.msg_count)}条` : ''}</small>
          </span>`).join('')}</div>` : `<div class="aw-soc-empty">这一年没有主动删掉好友，每一段联结都好好留着。</div>`}

        ${dmCnt > 8 ? `<div class="aw-soc-foot-note">另有 ${nf(dmCnt - 8)} 位未在此展开，完整名单与共同群找回线索可在「通讯录 → 曾经的好友」查看。</div>` : (dmCnt > 0 ? `<div class="aw-soc-foot-note">说明：微信不存历史删除时间，未开启实时追踪前以「当年最后联络后已移出好友列表」为准。</div>` : '')}
      </div>

      <!-- 4. 今年删了我 / 拒收我的好友 -->
      <div class="aw-soc-card del-peer">
        <div class="aw-soc-head">
          <div>
            <div class="aw-soc-title">💔 删了我 / 拒收我的好友</div>
            <div class="aw-soc-sub">${esc(dpSubText)}</div>
          </div>
          <div class="aw-soc-num"><span data-odo="${dpCnt}">${nf(dpCnt)}</span><small>位</small></div>
        </div>

        ${dpItems.length ? `<div class="aw-soc-peer-list">${dpItems.map(it => `
          <div class="aw-soc-peer-row${it.recovered ? ' recovered' : ''}">
            ${avatarHtml(rep.account, it.wxid, it.name, 'round', offline)}
            <div class="aw-soc-peer-main">
              <div class="aw-soc-peer-name aw-priv">${esc(it.name)}</div>
              <div class="aw-soc-peer-meta">${esc(it.event_date)} · ${it.kind === 'blocked' ? '消息被对方拒收（拉黑）' : '发消息触发朋友验证'}${it.year_msg_count ? ` · 当年聊过 ${nf(it.year_msg_count)} 条` : ''}</div>
            </div>
            <span class="aw-soc-badge ${it.recovered ? 'rec' : 'active'}">${it.recovered ? (it.recovered_date ? `${esc(it.recovered_date)} 已重逢` : '后来已重逢') : (it.kind === 'blocked' ? '被对方拒收' : '至今仍单向')}</span>
          </div>`).join('')}</div>` : `<div class="aw-soc-empty">今年没有触发过被好友单向删除或拒收的提示，全员双向奔赴 💚</div>`}
      </div>
    </div>
  </div>`;
}

/** 第 6 幕：十二个月彩色胶带陪伴墙 */
function renderScene5(rep, offline) {
  const mc = (rep.wrapped || {}).monthly_companions || {};
  const months = mc.months || [];
  const mvp = mc.mvp;

  const cards = months.map((m, i) => {
    const rot = MONTH_ROT[i % 12];
    const dims = m.dims || {};
    if (!m.total) {
      return `<div class="aw-mcard" style="--rot:${rot}deg;--tape:${m.tape};opacity:.55">
        <div class="aw-mcard-tape"></div>
        <div class="aw-mcard-top">
          <span class="aw-ava round" style="background:#d6ded9;color:#6c7b72">${m.month}</span>
          <div style="min-width:0">
            <div class="aw-mcard-name" style="color:#85938a">本月暂未留痕</div>
          </div>
          <span class="aw-mcard-badge">${String(m.month).padStart(2, '0')}月</span>
        </div>
        <div class="aw-mcard-foot">这一月在静静蓄力中…</div>
      </div>`;
    }
    return `<div class="aw-mcard" style="--rot:${rot}deg;--tape:${m.tape}">
      <div class="aw-mcard-tape"></div>
      <div class="aw-mcard-top">
        ${avatarHtml(rep.account, m.wxid, m.name, 'round', offline)}
        <div style="min-width:0">
          <div class="aw-mcard-name aw-priv" title="${esc(m.name)}">${esc(m.name)}</div>
          <div class="aw-mcard-score">${m.score} 分</div>
        </div>
        <span class="aw-mcard-badge">${String(m.month).padStart(2, '0')}月</span>
      </div>
      <div class="aw-mcard-dims">
        <div class="aw-mdim">互动 ${dims.interaction || 0}<div class="aw-mdim-bar"><div class="aw-mdim-fill" style="width:${dims.interaction || 0}%"></div></div></div>
        <div class="aw-mdim">速度 ${dims.speed || 0}<div class="aw-mdim-bar"><div class="aw-mdim-fill" style="width:${dims.speed || 0}%"></div></div></div>
        <div class="aw-mdim">连续 ${dims.streak || 0}<div class="aw-mdim-bar"><div class="aw-mdim-fill" style="width:${dims.streak || 0}%"></div></div></div>
        <div class="aw-mdim">覆盖 ${dims.coverage || 0}<div class="aw-mdim-bar"><div class="aw-mdim-fill" style="width:${dims.coverage || 0}%"></div></div></div>
      </div>
      <div class="aw-mcard-foot">共 ${nf(m.total)} 条 · ${nf(m.turns)} 轮 · ${m.active_days} 天</div>
    </div>`;
  }).join('');

  return `<div class="aw-scene">
    <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:14px;flex-wrap:wrap;margin-bottom:14px">
      <div>
        <h2 class="aw-h1" style="margin-bottom:4px">十二个月的陪伴墙</h2>
        <div style="font-size:13.5px;color:#5a6b61">每个月综合互动、回复速度、连续性与陪伴天数，选出你当月最亲近的主角（悬停卡片可扶正细看）。</div>
      </div>
      ${mvp ? `<div class="aw-s1-highlight" style="padding:8px 14px">
        ${avatarHtml(rep.account, mvp.wxid, mvp.name, 'round', offline)}
        <div>
          <div class="aw-s1-hl-label">👑 年度总主演</div>
          <div class="aw-s1-hl-name aw-priv" style="font-size:14px">${esc(mvp.name)} · 霸榜 ${mvp.months} 个月</div>
        </div>
      </div>` : ''}
    </div>

    <div class="aw-pinboard">
      <div class="aw-month-wall">${cards}</div>
    </div>
  </div>`;
}

/** 第 6 幕：实体摊开《微信年度词典》 & 表情宇宙 */
function renderScene6(rep, state, offline) {
  const dict = (rep.wrapped || {}).dictionary || {};
  const entries = dict.entries || [];
  const dIdx = Math.min(state.dictIdx || 0, Math.max(0, entries.length - 1));
  const cur = entries[dIdx] || null;

  const em = (rep.wrapped || {}).emoji_universe || {};
  const faces = em.wx_faces_top || [];
  const unis = em.unicode_top || [];
  const revived = em.revived_faces || [];
  const stackFaces = faces.slice(0, 5);
  const stackTop = state.stackIdx % Math.max(1, stackFaces.length);
  const emTab = state.emojiTab || 'wx';
  const sns = rep.sns || {};

  // 3D 表情叠层卡堆
  const stackCards = stackFaces.length
    ? stackFaces.map((f, i) => {
        const pos = (i - stackTop + stackFaces.length) % stackFaces.length;
        const tx = pos === 0 ? 0 : (pos % 2 === 1 ? -44 - pos * 12 : 44 + pos * 12);
        const rot = pos === 0 ? 0 : (pos % 2 === 1 ? -7 - pos * 2 : 7 + pos * 2);
        const sc = Math.max(0.76, 1 - pos * 0.07);
        const z = 10 - pos;
        const op = pos > 3 ? 0.45 : 1 - pos * 0.14;
        return `<div class="aw-stack-card" style="transform:translateX(${tx}px) rotate(${rot}deg) scale(${sc});z-index:${z};opacity:${op}">
          ${faceImgHtml(f.name, offline, 44)}
          <b>× ${nf(f.count)}</b>
          <span>[${esc(f.name)}]</span>
        </div>`;
      }).join('')
    : '<div style="font-size:12.5px;color:#78887e">今年更偏爱纯文字或自定义表情包</div>';

  // 24h 斗图迷你柱状图
  const eh = em.by_hour || new Array(24).fill(0);
  const ehMax = Math.max(...eh, 1);
  const ehBars = eh.map((v, h) => {
    const pct = Math.max(8, Math.round(v / ehMax * 100));
    return `<div style="flex:1;height:${pct}%;border-radius:2px;background:${h === em.peak_hour ? '#07c160' : '#b7e3c9'}" title="${String(h).padStart(2, '0')}:00：${nf(v)} 个表情"></div>`;
  }).join('');

  // 下半部表情榜单内容
  let emTabHtml = '';
  if (emTab === 'wx') {
    emTabHtml = faces.length
      ? `<div class="aw-face-strip">${faces.slice(0, 12).map(f =>
          `<div class="aw-face-item">${faceImgHtml(f.name, offline, 24)}<span>${nf(f.count)}</span></div>`
        ).join('')}</div>`
      : '<div style="font-size:12px;color:#78887e;padding:12px 0">今年未使用微信内置小黄脸</div>';
  } else if (emTab === 'uni') {
    emTabHtml = unis.length
      ? `<div class="aw-face-strip">${unis.slice(0, 12).map(u =>
          `<div class="aw-face-item"><span class="ue">${esc(u.emoji)}</span><span>${nf(u.count)}</span></div>`
        ).join('')}</div>`
      : '<div style="font-size:12px;color:#78887e;padding:12px 0">今年未使用 Unicode Emoji</div>';
  } else {
    emTabHtml = revived.length
      ? `<div style="display:flex;flex-direction:column;gap:6px;margin-top:6px">${revived.slice(0, 4).map(r => `
          <div style="display:flex;align-items:center;gap:8px;font-size:12px;background:#f7faf8;padding:6px 9px;border-radius:9px">
            ${faceImgHtml(r.name, offline, 22)}
            <b>[${esc(r.name)}]</b>
            <span style="color:#6d7c72">沉睡 <b>${r.max_gap_days}</b> 天后再度启用</span>
            <span style="margin-left:auto;color:#07944a;font-weight:700">×${nf(r.count)}</span>
          </div>`).join('')}</div>`
      : '<div style="font-size:12px;color:#78887e;padding:12px 0">你的常用表情全年都很稳定，没有沉睡超过 45 天又回温的哦</div>';
  }

  return `<div class="aw-scene">
    <h2 class="aw-h1">你的年度词典 & 表情宇宙</h2>
    <p class="aw-lead">
      你一共说过 <b>${nf(dict.unique_phrases)}</b> 种不同的高频短句，发出了 <b class="aw-em">${nf(em.total)}</b> 次表情
      （自定义表情包 ${nf(em.sticker_total)} · 小黄脸 ${nf(em.wx_face_total)} · Emoji ${nf(em.unicode_total)}）。
    </p>

    <div class="aw-s6-grid">
      <!-- 摊开的宣纸词典 -->
      <div class="aw-dict-book">
        <div class="aw-dict-page">
          <div class="aw-dict-runhead">
            <span>微信年度词典 · 正编</span>
            <span>${rep.year} 典藏印本</span>
          </div>
          ${cur ? `
            <div class="aw-dict-entry-word aw-priv">${esc(cur.word)}</div>
            <div class="aw-dict-pos">【年度口头禅 · 第 ${dIdx + 1} 位】 ${cur.char_len} 字 · 占短句 ${cur.share_pct}%</div>
            <div class="aw-dict-def">
              全年脱口而出 <b>${nf(cur.count)}</b> 次，平均每 <b>${cur.avg_days}</b> 个活跃日就要说上一次，早已刻进你的聊天肌肉记忆。
            </div>
            <div class="aw-dict-ev-h">📖 聊天原话书证</div>
            ${(cur.evidences || []).slice(0, 4).map(ev => `
              <div class="aw-dict-ev aw-priv">
                <small>${esc(ev.date)} · ${esc(ev.chat_name)}</small>「${esc(ev.text)}」
              </div>
            `).join('') || '<div class="aw-dict-ev">（暂无原话样本）</div>'}
          ` : '<div style="margin:auto;color:#8c8270;font-size:13px">暂无足够短句词条</div>'}
        </div>

        <div class="aw-dict-page">
          <div class="aw-dict-runhead">
            <span>词目索引（点击翻阅）</span>
            <span>共收录 ${entries.length} 条</span>
          </div>
          <div class="aw-dict-index">
            ${entries.map((e, i) => `
              <button type="button" class="aw-dict-row${i === dIdx ? ' on' : ''}" data-didx="${i}">
                <span style="opacity:.5;width:20px">${String(i + 1).padStart(2, '0')}</span>
                <span class="aw-priv" style="max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(e.word)}</span>
                <span class="aw-dict-dots"></span>
                <span class="aw-dict-cnt">${nf(e.count)}</span>
              </button>
            `).join('')}
          </div>
        </div>
      </div>

      <!-- 表情宇宙 -->
      <div class="aw-emoji-panel">
        <div class="aw-emoji-box">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <span style="font-size:12px;font-weight:700;color:#415247">🎭 3D 表情卡堆（点击牌堆切牌）</span>
            <span style="font-size:11px;color:#07944a;font-weight:600">最爱 ${esc(em.peak_weekday_cn || '')} ${String(em.peak_hour || 0).padStart(2, '0')}:00 斗图</span>
          </div>
          <div class="aw-face-stack" id="aw-face-stack" title="点击切换下一张热门表情">${stackCards}</div>
          <div style="height:28px;display:flex;align-items:flex-end;gap:2px;margin-top:8px">${ehBars}</div>
          <div style="display:flex;justify-content:space-between;font-size:10.5px;color:#76867c;margin-top:4px">
            <span>00:00</span>
            <span>${em.top_sticker_partner ? `最佳斗图搭子：<b class="aw-priv">${esc(em.top_sticker_partner.name)}</b>（${nf(em.top_sticker_partner.count)} 个）` : `活跃 ${nf(em.active_days)} 天 · 日均 ${em.daily_avg} 个`}</span>
            <span>23:00</span>
          </div>
        </div>

        <div class="aw-emoji-box">
          <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px">
            <button type="button" class="aw-top-btn${emTab === 'wx' ? ' on' : ''}" data-emtab="wx" style="height:24px;font-size:11px">小黄脸 (${faces.length})</button>
            <button type="button" class="aw-top-btn${emTab === 'uni' ? ' on' : ''}" data-emtab="uni" style="height:24px;font-size:11px">Unicode (${unis.length})</button>
            <button type="button" class="aw-top-btn${emTab === 'rev' ? ' on' : ''}" data-emtab="rev" style="height:24px;font-size:11px">沉睡回温 (${revived.length})</button>
          </div>
          ${emTabHtml}
        </div>

        ${sns.available ? `<div class="aw-emoji-box" style="padding:10px 14px;background:linear-gradient(135deg,#f1fbf5,#ffffff)">
          <div style="font-size:11.5px;font-weight:700;color:#078f46">🌅 独家 · 朋友圈年度剪影</div>
          <div style="font-size:12px;color:#3d4d43;margin-top:4px;line-height:1.6">
            发布 <b>${nf(sns.my_posts)}</b> 条动态（${nf(sns.my_images)} 图 / ${nf(sns.my_videos)} 视频）·
            收获 <b>${nf(sns.my_likes_received)}</b> 赞 & <b>${nf(sns.my_comments_received)}</b> 评 ·
            刷圈 <b>${nf(sns.timeline_total)}</b> 条
          </div>
        </div>` : ''}
      </div>
    </div>
  </div>`;
}

/** 第 8 幕：终章 Bento 典藏海报 */
function renderScene7(rep, state, offline) {
  const w = rep.wrapped || {};
  const ov = w.overview || {};
  const sc = w.schedule || {};
  const tp = w.typing || {};
  const air = w.airline || {};
  const soc = w.social_changes || null;
  const mc = w.monthly_companions || {};
  const dict = w.dictionary || {};
  const em = w.emoji_universe || {};
  const sns = rep.sns || {};
  const pay = rep.pay || {};
  const p = rep.persona || {};

  // 7×24 蓝色作息切片矩阵
  const wh = sc.weekday_hours || Array.from({ length: 7 }, () => new Array(24).fill(0));
  const whMax = Math.max(...wh.flat(), 1);
  const mxCells = wh.flat().map((v, i) => {
    const r = v / whMax;
    const cls = !v ? '' : r >= 0.72 ? 'c4' : r >= 0.45 ? 'c3' : r >= 0.2 ? 'c2' : 'c1';
    const d = Math.floor(i / 24), h = i % 24;
    return `<div class="aw-mx-cell ${cls}" title="${WD_FULL[d]} ${String(h).padStart(2, '0')}:00：${nf(v)} 条"></div>`;
  }).join('');

  const top5 = (air.top_routes || []).slice(0, 5);
  const top5Max = Math.max(...top5.map(x => x.total), 1);
  const topWords = (dict.entries || []).slice(0, 6);
  const topLiker = (sns.top_likers || [])[0] || null;
  const nc = sc.night_companion;
  const tc = ov.top_contact;
  const bd = ov.busiest_day || {};
  const init = air.initiator || {};
  const rs = air.reply_speed || {};

  return `<div class="aw-scene">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px;flex-wrap:wrap">
      <div>
        <div style="font-size:11.5px;font-weight:700;color:#07a853;letter-spacing:.6px">✨ ${rep.year} WECHAT MEMORY · BENTO POSTER</div>
        <h2 class="aw-h1" style="margin:2px 0 0;font-size:24px">
          <span class="aw-priv">${esc(rep.owner_name || rep.account)}</span> 的 ${rep.year} 典藏纪念海报 · ${esc(p.title || '')}
        </h2>
      </div>
      <div style="font-size:12px;color:#5e7065">点右上角「👁️ 隐私打码」可一键脱敏截图分享</div>
    </div>

    <div class="aw-bento">
      <!-- 行 1：全年消息 + 头号搭子 + 星空深夜守护 -->
      <div class="aw-bc span-5">
        <div class="aw-bc-h"><span>📊 全年收发总量</span><span>活跃 ${nf(ov.active_days)} 天 · 连聊 ${nf((ov.longest_streak || {}).days)} 天</span></div>
        <div style="display:flex;align-items:baseline;gap:10px">
          <div class="aw-bc-big" data-odo="${ov.total || 0}">${nf(ov.total)}</div>
          <span class="aw-bc-sub">发 ${nf(ov.sent_total)} / 收 ${nf(ov.recv_total)} · 聊过 ${nf(ov.sent_people_count)} 会话</span>
        </div>
        <div style="margin-top:4px">${renderInteractiveHeatmapSvg(rep.year, state.hmModel, true)}</div>
      </div>

      <div class="aw-bc span-4">
        <div class="aw-bc-h"><span>💚 年度头号搭子</span><span>${bd.date ? `最疯日 ${esc(bd.date.slice(5))}` : ''}</span></div>
        ${tc ? `<div style="display:flex;align-items:center;gap:10px;margin:2px 0">
          ${avatarHtml(rep.account, tc.wxid, tc.name, 'round', offline)}
          <div style="min-width:0">
            <div style="font-size:16px;font-weight:800;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" class="aw-priv">${esc(tc.name)}</div>
            <div class="aw-bc-sub">全年 <b>${nf(tc.total)}</b> 条（发 ${nf(tc.sent)} · 收 ${nf(tc.recv)}）</div>
          </div>
        </div>` : '<div class="aw-bc-big">—</div>'}
        ${bd.date ? `<div class="aw-bc-sub" style="margin-top:auto">🔥 ${esc(bd.date)} 单日狂聊 <b>${nf(bd.count)}</b> 条（平时的 ${bd.multiple}×）</div>` : ''}
      </div>

      <div class="aw-bc span-3 night">
        <div class="aw-bc-h"><span>🌙 凌晨守夜</span><span>${sc.late_night_ratio || 0}%</span></div>
        <div class="aw-bc-big">${nf(sc.late_night_count)}</div>
        <div class="aw-bc-sub">
          ${nc ? `守夜人：<b class="aw-priv" style="color:#fff">${esc(nc.name)}</b>（${nf(nc.total)} 条）` : '作息规律 · 很少熬夜'}
        </div>
        <div class="aw-bc-sub" style="margin-top:auto">时段人格：${esc((sc.persona || {}).title || '')}</div>
      </div>

      <!-- 行 2：十二个月圆环主演列 -->
      <div class="aw-bc span-12">
        <div class="aw-bc-h">
          <span>🗓️ 十二个月陪伴主角</span>
          <span>${mc.mvp ? `👑 年度总主演：<b class="aw-priv">${esc(mc.mvp.name)}</b>（${mc.mvp.months} 个月）` : ''}</span>
        </div>
        <div class="aw-bento-months">
          ${(mc.months || []).map(m => `
            <div class="aw-bm-col">
              ${m.total ? avatarHtml(rep.account, m.wxid, m.name, 'round', offline) : '<span class="aw-ava round" style="background:#e6ece8;color:#8e9d94">—</span>'}
              <span class="aw-bm-nm aw-priv">${esc(m.name || '—')}</span>
              <span>${m.month}月</span>
            </div>
          `).join('')}
        </div>
      </div>

      <!-- 行 3：7×24 蓝色作息矩阵 + 字数名著 + 年度口头禅 -->
      <div class="aw-bc span-5">
        <div class="aw-bc-h"><span>🕒 7×24 聊天作息矩阵</span><span>峰值 ${esc(sc.peak_weekday_cn || '')} ${String(sc.peak_hour || 0).padStart(2, '0')}:00</span></div>
        <div class="aw-matrix-grid">${mxCells}</div>
        <div class="aw-bc-sub">工作日日均 ${nf(sc.workday_avg)} · 周末日均 ${nf(sc.weekend_avg)} · 最安静 ${String((sc.quietest_hour || {}).hour || 0).padStart(2, '0')}:00</div>
      </div>

      <div class="aw-bc span-4">
        <div class="aw-bc-h"><span>⌨️ 敲出的字与声波</span><span>${nf(tp.total_keystrokes)} 次敲击</span></div>
        <div class="aw-bc-big">${nf(tp.me_chars)} 字</div>
        <div class="aw-bc-sub">≈ ${esc((tp.metaphor || {}).book_title || '')}（${nf((tp.metaphor || {}).a4_pages)} 页 A4 纸）</div>
        <div class="aw-bc-sub" style="margin-top:auto">🎙️ 语音发 ${nf((tp.voice_call || {}).voice_sent_count)} / 收 ${nf((tp.voice_call || {}).voice_recv_count)} · 通话 ${nf((tp.voice_call || {}).call_total)} 次</div>
      </div>

      <div class="aw-bc span-3">
        <div class="aw-bc-h"><span>📖 年度口头禅</span><span>共 ${nf(dict.unique_phrases)} 种</span></div>
        <div class="aw-bento-pills" style="margin-top:2px">
          ${topWords.map((w, i) => `<span class="aw-bento-pill aw-priv" style="${i === 0 ? 'background:#fdf1ef;border-color:#f2ccc6;color:#9c2b23' : ''}">${esc(w.word)} ×${nf(w.count)}</span>`).join('') || '<span class="aw-bc-sub">—</span>'}
        </div>
      </div>

      <!-- 行 4：回复速度 + Top5 航线 + 表情宇宙&朋友圈 -->
      <div class="aw-bc span-4">
        <div class="aw-bc-h"><span>⚡ 回复速度 & 主动率</span><span>中位 P50</span></div>
        <div class="aw-bc-big">${esc(rs.p50_text || '—')}</div>
        <div class="aw-bc-sub">P90：${esc(rs.p90_text || '—')} · 我先开口占 <b>${init.me_first_pct || 50}%</b></div>
        ${init.mutual_best ? `<div class="aw-bc-sub" style="margin-top:auto">⚖️ 势均力敌：<b class="aw-priv">${esc(init.mutual_best.name)}</b></div>` : ''}
      </div>

      <div class="aw-bc span-4">
        <div class="aw-bc-h"><span>✈️ Top 5 私聊航线</span><span>共 ${nf(air.route_count)} 条</span></div>
        <div style="display:flex;flex-direction:column;gap:5px;margin-top:2px">
          ${top5.map(r => `
            <div style="display:grid;grid-template-columns:minmax(0,1fr) 68px 46px;align-items:center;gap:6px;font-size:11.5px">
              <span class="aw-priv" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600">${esc(r.name)}</span>
              <div style="height:6px;border-radius:99px;background:#eef3f0;overflow:hidden">
                <div style="width:${Math.round(r.total / top5Max * 100)}%;height:100%;background:linear-gradient(90deg,#07c160,#48df8c)"></div>
              </div>
              <span style="text-align:right;font-variant-numeric:tabular-nums;color:#526358">${nf(r.total)}</span>
            </div>
          `).join('') || '<span class="aw-bc-sub">暂无私聊记录</span>'}
        </div>
      </div>

      <div class="aw-bc span-4">
        <div class="aw-bc-h"><span>😊 表情宇宙${sns.available ? ' & 朋友圈' : ''}</span><span>${nf(em.total)} 个表情</span></div>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:2px 0">
          ${(em.wx_faces_top || []).slice(0, 6).map(f => `<span title="[${esc(f.name)}] ×${f.count}" style="display:inline-flex;align-items:center;gap:2px;font-size:11px;color:#07944a;font-weight:700">${faceImgHtml(f.name, offline, 20)}${nf(f.count)}</span>`).join('') || '<span class="aw-bc-sub">—</span>'}
        </div>
        ${sns.available ? `<div class="aw-bc-sub" style="margin-top:auto">🌅 朋友圈发 <b>${nf(sns.my_posts)}</b> 条 · 获 <b>${nf(sns.my_likes_received)}</b> 赞${topLiker ? ` · 点赞王 <b class="aw-priv">${esc(topLiker.name)}</b>` : ''}</div>` : ''}
      </div>

      <!-- 行 5：年度社交版图变迁 -->
      ${soc ? (() => {
        const snf = soc.new_friends || {};
        const sng = soc.new_groups || {};
        const sdm = soc.deleted_by_me || {};
        const sdp = soc.deleted_by_peer || {};
        const dpNames = (sdp.items || []).slice(0, 3).map(x => x.name).join('、');
        const dmNames = (sdm.items || []).slice(0, 2).map(x => x.name).join('、');
        return `<div class="aw-bc span-12">
          <div class="aw-bc-h">
            <span>🧭 ${rep.year} 社交版图变迁 · 相逢与告别</span>
            <span>新好友 +${nf(snf.count)} · 新群聊 +${nf(sng.count)} · 我删 ${nf(sdm.count)} 位 · 被删/拒收 ${nf(sdp.count)} 位</span>
          </div>
          <div class="aw-bento-soc">
            <div class="aw-bsoc-cell">
              <div class="aw-bsoc-k">✨ 新增好友</div>
              <div class="aw-bsoc-v">+${nf(snf.count)} 位</div>
              <div class="aw-bsoc-s">${snf.top_chat ? `最能聊：<b class="aw-priv">${esc(snf.top_chat.name)}</b>（${nf(snf.top_chat.total)}）` : '暂无新友私聊'}</div>
            </div>
            <div class="aw-bsoc-cell">
              <div class="aw-bsoc-k">🏠 新增群聊</div>
              <div class="aw-bsoc-v">+${nf(sng.count)} 个</div>
              <div class="aw-bsoc-s">${sng.top_chat ? `最活跃：<b class="aw-priv">${esc(sng.top_chat.name)}</b>（发 ${nf(sng.top_chat.me_count)}）` : '暂无新群发言'}</div>
            </div>
            <div class="aw-bsoc-cell amber">
              <div class="aw-bsoc-k">🍂 我删好友</div>
              <div class="aw-bsoc-v">${nf(sdm.count)} 位</div>
              <div class="aw-bsoc-s">${dmNames ? `<span class="aw-priv">${esc(dmNames)}</span>${(sdm.count || 0) > 2 ? ' 等' : ''}` : '全年未删好友'}</div>
            </div>
            <div class="aw-bsoc-cell${(sdp.count || 0) > 0 ? ' warn' : ''}">
              <div class="aw-bsoc-k">💔 删了我 / 拒收</div>
              <div class="aw-bsoc-v">${nf(sdp.count)} 位</div>
              <div class="aw-bsoc-s">${dpNames ? `<span class="aw-priv">${esc(dpNames)}</span>${(sdp.count || 0) > 3 ? ' 等' : ''}` : '全年双向奔赴零失联'}</div>
            </div>
          </div>
        </div>`;
      })() : ''}

      <!-- 行 6：年度荣誉带 -->
      <div class="aw-bc span-12" style="padding:10px 14px">
        <div class="aw-honor-strip">
          <span style="font-size:11.5px;font-weight:800;color:#07944a">🏆 年度荣誉勋章</span>
          ${ov.top_group ? `<span class="aw-honor-item">🏠 最热群：<b class="aw-priv">${esc(ov.top_group.name)}</b></span>` : ''}
          ${(tp.voice_call || {}).most_called ? `<span class="aw-honor-item">📞 通话冠军：<b class="aw-priv">${esc(tp.voice_call.most_called.name)}</b></span>` : ''}
          ${em.top_sticker_partner ? `<span class="aw-honor-item">🎭 斗图搭子：<b class="aw-priv">${esc(em.top_sticker_partner.name)}</b></span>` : ''}
          ${topLiker ? `<span class="aw-honor-item">❤️ 铁杆点赞王：<b class="aw-priv">${esc(topLiker.name)}</b></span>` : ''}
          ${(p.tags || []).slice(0, 3).map(t => `<span class="aw-honor-item">${esc(t)}</span>`).join('')}
        </div>
      </div>

      ${pay.available ? (() => {
        const pf = (v) => '¥' + (Number(v) || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        const topCats = (pay.top_categories || []).slice(0, 3);
        const tm = pay.top_merchant;
        const pm = pay.peak_month;
        const mx = pay.max_single;
        return `<div class="aw-bc span-12">
          <div class="aw-bc-h">
            <span>💰 ${rep.year} 微信消费账单高光</span>
            <span>共 ${nf(pay.expense_count)} 笔支出${pay.refund > 0 ? ` · 商户退款 ${pf(pay.refund)}` : ''}${pm ? ` · 峰值 ${pm.month} 月 (${pf(pm.amount)})` : ''}</span>
          </div>
          <div class="aw-bento-soc">
            <div class="aw-bsoc-cell">
              <div class="aw-bsoc-k">💳 全年净消费</div>
              <div class="aw-bsoc-v aw-priv">${pf(pay.net_expense)}</div>
              <div class="aw-bsoc-s">${pay.income > 0 ? `全年入账 <b class="aw-priv">${pf(pay.income)}</b>` : `共 ${nf(pay.expense_count)} 笔`}</div>
            </div>
            <div class="aw-bsoc-cell">
              <div class="aw-bsoc-k">🎯 头号消费用途</div>
              <div class="aw-bsoc-v">${topCats[0] ? `${esc(topCats[0].icon)} ${esc(topCats[0].label)}` : '—'}</div>
              <div class="aw-bsoc-s">${topCats[0] ? `占 ${topCats[0].share}% · <span class="aw-priv">${pf(topCats[0].amount)}</span>` : '暂无分类'}</div>
            </div>
            <div class="aw-bsoc-cell">
              <div class="aw-bsoc-k">🏪 花钱最多去处</div>
              <div class="aw-bsoc-v aw-priv" style="font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${tm ? esc(tm.merchant) : '—'}</div>
              <div class="aw-bsoc-s">${tm ? `${nf(tm.count)} 笔 · <b class="aw-priv">${pf(tm.amount)}</b>` : '—'}</div>
            </div>
            <div class="aw-bsoc-cell amber">
              <div class="aw-bsoc-k">🔥 年度最大单笔</div>
              <div class="aw-bsoc-v aw-priv">${mx ? pf(mx.amount) : '—'}</div>
              <div class="aw-bsoc-s">${mx ? `<span class="aw-priv">${esc(mx.merchant)}</span>（${esc(mx.date)}）` : '—'}</div>
            </div>
          </div>
        </div>`;
      })() : ''}

      ${sns.available && ((sns.top_posts || []).length || (sns.locations || []).length) ? `
      <div class="aw-bc span-12">
        <div class="aw-bc-h">
          <span>🌅 ${rep.year} 独家朋友圈年度高光</span>
          <span>发 ${nf(sns.my_posts)} 条 · 获 ${nf(sns.my_likes_received)} 赞 · 获 ${nf(sns.my_comments_received)} 评 · 刷圈 ${nf(sns.timeline_total)} 条</span>
        </div>
        ${(sns.top_posts || []).length ? `<div class="aw-sns-strip">${(sns.top_posts || []).slice(0, 3).map(pt => `
          <div class="aw-sns-mini">
            <div class="aw-sns-mini-d">${esc(pt.date)}${pt.media_count ? ` · ${pt.media_count} 媒体` : ''}</div>
            <div class="aw-sns-mini-t aw-priv">${esc(pt.text)}</div>
            <div class="aw-sns-mini-m">❤️ ${nf(pt.likes)} 赞 · 💬 ${nf(pt.comments)} 评</div>
          </div>`).join('')}</div>` : ''}
        ${(sns.locations || []).length ? `<div class="aw-bento-pills" style="margin-top:4px">${(sns.locations || []).slice(0, 8).map(l => `<span class="aw-bento-pill aw-priv">📍 ${esc(l.name)} ×${l.count}</span>`).join('')}</div>` : ''}
      </div>` : ''}
    </div>
  </div>`;
}

/* ── 主挂载引擎（支持在线模式 & 离线 HTML 复用） ──────────── */

export function mountWrappedAnnual(container, report, opts = {}) {
  unmountWrappedAnnual();
  if (!container || !report || !report.wrapped) return;

  const offline = Boolean(opts.offline);
  const onExport = opts.onExport || (() => exportWrappedAnnualHtml(report));
  const onExportImages = opts.onExportImages || (() => exportWrappedAnnualImagesZip(report, { privacy: state.privacy }));
  const state = {
    scene: 0,
    privacy: false,
    fullscreen: false,
    skyDay: -1,         // 第 2 幕：-1=全年，0..6=周一..周日
    routeIdx: 0,        // 第 4 幕：选中航线索引
    dictIdx: 0,         // 第 6 幕：选中词典索引
    stackIdx: 0,        // 第 6 幕：3D 表情卡堆顶牌索引
    emojiTab: 'wx',     // 第 6 幕：wx / uni / rev
    hmFilter: -1,       // 第 1 幕：热力图色阶筛选 -1=全部
    hmModel: buildHeatmapModel(report.year, (report.chat || {}).heatmap || []),
  };
  activePrivacyState = false;

  function stageTheme() {
    if (state.scene === 1) {
      const sc = (report.wrapped || {}).schedule || {};
      const hrs = state.skyDay < 0 ? (sc.by_hour || []) : ((sc.weekday_hours || [])[state.skyDay] || []);
      const pk = hrs.length ? hrs.indexOf(Math.max(...hrs, 0)) : 14;
      return skyThemeForHour(pk);
    }
    if (state.scene === 3) return 'theme-dark';
    if (state.scene === 4) return 'theme-social';
    if (state.scene === 5) return 'theme-board';
    if (state.scene === 7) return 'theme-bento';
    return '';
  }

  function render() {
    const theme = stageTheme();
    const cls = ['aw-stage', theme, state.privacy ? 'is-privacy' : '', state.fullscreen ? 'is-fullscreen' : '']
      .filter(Boolean).join(' ');

    let bodyHtml = '';
    if (state.scene === 0) bodyHtml = renderScene1(report, state, offline);
    else if (state.scene === 1) bodyHtml = renderScene2(report, state, offline);
    else if (state.scene === 2) bodyHtml = renderScene3(report, state);
    else if (state.scene === 3) bodyHtml = renderScene4(report, state, offline);
    else if (state.scene === 4) bodyHtml = renderSceneSocial(report, offline);
    else if (state.scene === 5) bodyHtml = renderScene5(report, offline);
    else if (state.scene === 6) bodyHtml = renderScene6(report, state, offline);
    else bodyHtml = renderScene7(report, state, offline);

    container.innerHTML = `<section class="${cls}" id="aw-stage">
      <header class="aw-topbar">
        <nav class="aw-chapters" aria-label="年度报告八幕导览">
          ${CHAPTERS.map((ch, i) => `
            <button type="button" class="aw-chap-pill${i === state.scene ? ' on' : ''}" data-chap="${i}">${esc(ch.short)}</button>
          `).join('')}
        </nav>
        <div class="aw-top-ops">
          <button type="button" class="aw-top-btn${state.privacy ? ' on' : ''}" id="aw-btn-priv" title="模糊好友姓名、头像与原话，悬停单项可临时看清">
            ${state.privacy ? '🙈 已打码' : '👁️ 隐私打码'}
          </button>
          <button type="button" class="aw-top-btn${state.fullscreen ? ' on' : ''}" id="aw-btn-fs" title="切换全屏影院沉浸模式（Esc 退出）">
            ${state.fullscreen ? '✕ 退出全屏' : '⛶ 全屏影院'}
          </button>
          ${offline ? '' : '<button type="button" class="aw-top-btn" id="aw-btn-exp-img" title="将 8 幕全部画卷 + 完整长图导出为 9 张高清 PNG 压缩包 (ZIP)">🖼️ 导出图集 ZIP</button>'}
          ${offline ? '' : '<button type="button" class="aw-top-btn" id="aw-btn-exp" title="导出独立 8 幕离线 HTML 纪念册">⬇ 离线 HTML</button>'}
        </div>
      </header>

      <div class="aw-body" id="aw-body">${bodyHtml}</div>

      <footer class="aw-foot">
        <span>${report.year} 微信记忆 · ${CHAPTERS[state.scene].title}（← / → 键盘切幕）</span>
        <div class="aw-dots">
          ${CHAPTERS.map((ch, i) => `<button type="button" class="aw-dot${i === state.scene ? ' on' : ''}" data-chap="${i}" aria-label="${esc(ch.title)}"></button>`).join('')}
        </div>
        <div class="aw-nav-group">
          <button type="button" class="aw-nav-btn" id="aw-prev" ${state.scene === 0 ? 'disabled' : ''}>← 上一幕</button>
          <button type="button" class="aw-nav-btn" id="aw-next" ${state.scene === CHAPTERS.length - 1 ? 'disabled' : ''}>下一幕 →</button>
        </div>
      </footer>
    </section>`;

    bindEvents();
    animateOdometers(container.querySelector('#aw-body'));
  }

  function bindEvents() {
    // 章节切换 & 进度点 & 上下幕
    container.querySelectorAll('[data-chap]').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.chap);
        if (idx !== state.scene) { state.scene = idx; render(); }
      });
    });
    container.querySelector('#aw-prev')?.addEventListener('click', () => {
      if (state.scene > 0) { state.scene -= 1; render(); }
    });
    container.querySelector('#aw-next')?.addEventListener('click', () => {
      if (state.scene < CHAPTERS.length - 1) { state.scene += 1; render(); }
    });

    // 隐私打码（只切 class 不重绘整幕，避免数字重滚）
    container.querySelector('#aw-btn-priv')?.addEventListener('click', () => {
      state.privacy = !state.privacy;
      activePrivacyState = state.privacy;
      const stg = container.querySelector('#aw-stage');
      const btn = container.querySelector('#aw-btn-priv');
      if (stg) stg.classList.toggle('is-privacy', state.privacy);
      if (btn) {
        btn.classList.toggle('on', state.privacy);
        btn.textContent = state.privacy ? '🙈 已打码' : '👁️ 隐私打码';
      }
    });

    // 全屏影院模式
    container.querySelector('#aw-btn-fs')?.addEventListener('click', () => {
      state.fullscreen = !state.fullscreen;
      const stg = container.querySelector('#aw-stage');
      const btn = container.querySelector('#aw-btn-fs');
      if (stg) stg.classList.toggle('is-fullscreen', state.fullscreen);
      if (btn) {
        btn.classList.toggle('on', state.fullscreen);
        btn.textContent = state.fullscreen ? '✕ 退出全屏' : '⛶ 全屏影院';
      }
    });

    container.querySelector('#aw-btn-exp-img')?.addEventListener('click', () => onExportImages(state.privacy));
    container.querySelector('#aw-btn-exp')?.addEventListener('click', () => onExport());

    // 第 1 幕：365 天热力图色阶筛选 + 拖动圈选日期区间
    if (state.scene === 0) {
      const hmWrap = container.querySelector('#aw-hm-wrap');
      const statusEl = container.querySelector('#aw-hm-status');
      const cells = hmWrap ? Array.from(hmWrap.querySelectorAll('.aw-hm-cell')) : [];
      const applyFilter = () => {
        cells.forEach(c => {
          const lv = Number(c.dataset.lv);
          c.classList.toggle('dim', state.hmFilter >= 0 && lv !== state.hmFilter);
        });
      };
      applyFilter();

      container.querySelectorAll('.aw-hm-lv-btn').forEach(btn => {
        btn.addEventListener('click', () => {
          const lv = Number(btn.dataset.lv);
          state.hmFilter = (state.hmFilter === lv) ? -1 : lv;
          container.querySelectorAll('.aw-hm-lv-btn').forEach(b => b.classList.toggle('on', Number(b.dataset.lv) === state.hmFilter));
          applyFilter();
          if (statusEl) {
            statusEl.textContent = state.hmFilter >= 0
              ? `已高亮第 ${state.hmFilter} 级热度日期（再点一次取消筛选）`
              : `点亮 ${nf(state.hmModel.activeCount)} 天 · 按住鼠标在方格上拖动可圈选任意区间统计`;
          }
        });
      });

      // 鼠标拖动圈选日期范围
      let dragging = false;
      let startIdx = -1;
      const updateSelection = (endIdx) => {
        const lo = Math.min(startIdx, endIdx);
        const hi = Math.max(startIdx, endIdx);
        let sum = 0, act = 0;
        let d0 = '', d1 = '';
        cells.forEach(c => {
          const idx = Number(c.dataset.idx);
          const inSel = idx >= lo && idx <= hi;
          c.classList.toggle('sel', inSel);
          if (inSel) {
            const cnt = Number(c.dataset.cnt || 0);
            sum += cnt;
            if (cnt > 0) act += 1;
            if (!d0) d0 = c.dataset.date;
            d1 = c.dataset.date;
          }
        });
        if (statusEl && d0) {
          statusEl.textContent = `已圈选 ${d0.slice(5)} ~ ${d1.slice(5)}（共 ${hi - lo + 1} 天 · 活跃 ${act} 天 · 合计 ${nf(sum)} 条消息）`;
        }
      };
      if (hmWrap) {
        hmWrap.addEventListener('mousedown', (e) => {
          const cell = e.target.closest('.aw-hm-cell');
          if (!cell) return;
          e.preventDefault();
          dragging = true;
          startIdx = Number(cell.dataset.idx);
          updateSelection(startIdx);
          window.addEventListener('mouseup', () => { dragging = false; }, { once: true });
        });
        hmWrap.addEventListener('mouseover', (e) => {
          if (!dragging) return;
          const cell = e.target.closest('.aw-hm-cell');
          if (!cell) return;
          updateSelection(Number(cell.dataset.idx));
        });
      }
    }

    // 第 2 幕：周一至周日天空切换
    if (state.scene === 1) {
      container.querySelectorAll('.aw-wd-btn').forEach(btn => {
        btn.addEventListener('click', () => {
          const wd = Number(btn.dataset.wd);
          if (wd !== state.skyDay) { state.skyDay = wd; render(); }
        });
      });
    }

    // 第 3 幕：拟物键盘悬停显示单键精确敲击次数
    if (state.scene === 2) {
      const hint = container.querySelector('#aw-kbd-hint');
      const val = container.querySelector('#aw-kbd-val');
      const totalK = ((report.wrapped || {}).typing || {}).total_keystrokes || 0;
      container.querySelectorAll('#aw-kbd-rows .aw-key').forEach(k => {
        k.addEventListener('mouseenter', () => {
          const nm = k.dataset.key === 'SPACE' ? '空格键' : k.dataset.key === 'ENTER' ? '回车发送键' : `键帽 [ ${k.dataset.key} ]`;
          if (hint) hint.textContent = `${nm} · 你的高频指尖印记`;
          if (val) val.textContent = `约 ${nf(k.dataset.kcnt)} 次`;
        });
        k.addEventListener('mouseleave', () => {
          if (hint) hint.textContent = '悬停任意键帽查看敲击磨损热度（越深棕越常被按到）';
          if (val) val.textContent = `${nf(totalK)} 次敲击`;
        });
      });
    }

    // 第 4 幕：点击 Top 10 航线实时切换登机牌
    if (state.scene === 3) {
      container.querySelectorAll('.aw-route-row[data-ridx]').forEach(row => {
        row.addEventListener('click', () => {
          const idx = Number(row.dataset.ridx);
          if (idx !== state.routeIdx) { state.routeIdx = idx; render(); }
        });
      });
    }

    // 第 7 幕：词典翻页 + 3D 表情卡堆切牌 + 表情榜单标签切换
    if (state.scene === 6) {
      container.querySelectorAll('.aw-dict-row[data-didx]').forEach(btn => {
        btn.addEventListener('click', () => {
          const idx = Number(btn.dataset.didx);
          if (idx !== state.dictIdx) { state.dictIdx = idx; render(); }
        });
      });
      container.querySelector('#aw-face-stack')?.addEventListener('click', () => {
        state.stackIdx += 1;
        render();
      });
      container.querySelectorAll('[data-emtab]').forEach(btn => {
        btn.addEventListener('click', () => {
          const t = btn.dataset.emtab;
          if (t !== state.emojiTab) { state.emojiTab = t; render(); }
        });
      });
    }
  }

  // 全局键盘快捷键：← / → 切幕，Esc 退出全屏
  const onKeyDown = (e) => {
    if (!container.isConnected) { unmountWrappedAnnual(); return; }
    if (e.target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName)) return;
    if (e.key === 'Escape' && state.fullscreen) {
      state.fullscreen = false;
      render();
    } else if (e.key === 'ArrowRight' && state.scene < CHAPTERS.length - 1) {
      state.scene += 1;
      render();
    } else if (e.key === 'ArrowLeft' && state.scene > 0) {
      state.scene -= 1;
      render();
    }
  };
  document.addEventListener('keydown', onKeyDown);
  activeCleanup = () => document.removeEventListener('keydown', onKeyDown);

  render();
}

/* ── 独立自包含离线 8 幕 HTML 纪念册导出 ─────────────────── */

export async function exportWrappedAnnualHtml(report) {
  const toast = (window.SX && window.SX.toast) ? window.SX.toast : () => {};
  if (!report || !report.wrapped) {
    toast('请先加载年度报告', true);
    return;
  }

  // 拉取最新样式表与本模块核心渲染函数，构建 100% 离线可双击交互的单文件 HTML
  let cssText = '';
  let jsText = '';
  try {
    const [rc, rj] = await Promise.all([
      fetch('/pages/annual_wrapped.css', { cache: 'no-store' }),
      fetch('/pages/annual_wrapped.js', { cache: 'no-store' }),
    ]);
    if (rc.ok) cssText = await rc.text();
    if (rj.ok) jsText = await rj.text();
  } catch (_) {
    /* 网络异常时退化为空 */
  }

  // 去除 ESM export 关键字，使脚本可内联在普通 <script> 中脱离 HTTP 服务器双击运行
  const inlineJs = jsText
    .replace(/\bexport\s+async\s+function\b/g, 'async function')
    .replace(/\bexport\s+function\b/g, 'function');

  // 安全序列化 JSON（转义 </script> 防止提前闭合标签）
  const safeJson = JSON.stringify(report).replace(/</g, '\\u003c').replace(/>/g, '\\u003e');
  const year = report.year;
  const owner = esc(report.owner_name || report.account || '我');

  const html = `<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${year} 微信记忆 · 电影级八幕年度报告 · ${owner}</title>
<style>
  :root{--line:#e3e7e3}
  *{box-sizing:border-box}
  body{margin:0;padding:22px 16px 32px;background:#eef3ef;font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;color:#18201b}
  .offline-wrap{max-width:1180px;margin:0 auto}
  .offline-note{text-align:center;font-size:12px;color:#68786e;margin-top:14px}
  ${cssText}
</style></head><body>
<div class="offline-wrap">
  <div id="app"></div>
  <div class="offline-note">由本地「微信记忆 · Stories in WX」离线生成 · 100% 本地私密珍藏 · 支持 ← / → 切幕、一键隐私打码与全屏影院</div>
</div>
<script>
${inlineJs}
(function(){
  var REPORT = ${safeJson};
  mountWrappedAnnual(document.getElementById('app'), REPORT, { offline: true });
})();
</script></body></html>`;

  const blob = new Blob([html], { type: 'text/html;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `微信年度报告_${year}_八幕典藏版.html`;
  a.click();
  URL.revokeObjectURL(a.href);
  toast(`已导出 ${year} 离线八幕年度报告 HTML`);
}

/* ── 全套 9 张 2x 高清 PNG 图片集 (ZIP) 导出 ──────────────── */

function sceneThemeForExport(sceneIdx, report) {
  if (sceneIdx === 1) {
    const sc = (report.wrapped || {}).schedule || {};
    const hrs = sc.by_hour || [];
    const pk = hrs.length ? hrs.indexOf(Math.max(...hrs, 0)) : 14;
    return skyThemeForHour(pk);
  }
  if (sceneIdx === 3) return 'theme-dark';
  if (sceneIdx === 4) return 'theme-social';
  if (sceneIdx === 5) return 'theme-board';
  if (sceneIdx === 7) return 'theme-bento';
  return '';
}

function sceneBgForExport(theme) {
  if (theme === 'theme-dark') return '#08130e';
  if (theme === 'theme-sky-night') return '#0c152d';
  if (theme === 'theme-sky-dusk') return '#2a3354';
  if (theme === 'theme-sky-day') return '#5c8bc7';
  return '#eef3ef';
}

function buildExportSlides(report, privacy) {
  const year = report.year;
  const exportState = {
    scene: 0,
    privacy: !!privacy,
    fullscreen: false,
    skyDay: -1,
    routeIdx: 0,
    dictIdx: 0,
    stackIdx: 0,
    emojiTab: 'wx',
    hmFilter: -1,
    hmModel: buildHeatmapModel(year, (report.chat || {}).heatmap || []),
  };
  const renderers = [
    () => renderScene1(report, exportState, false),
    () => renderScene2(report, exportState, false),
    () => renderScene3(report, exportState),
    () => renderScene4(report, exportState, false),
    () => renderSceneSocial(report, false),
    () => renderScene5(report, false),
    () => renderScene6(report, exportState, false),
    () => renderScene7(report, exportState, false),
  ];

  const slideWidth = 1120;
  const canvasWidth = slideWidth + 44; // 含左右 22px 画布留白
  const privCls = privacy ? ' is-privacy' : '';
  const privTag = privacy ? ' · 隐私打码版' : '';

  // 离屏测量真实渲染高度，避免截图截断底部或留大块空边
  const probe = document.createElement('div');
  probe.style.cssText = `position:fixed;left:-99999px;top:0;width:${slideWidth}px;pointer-events:none;visibility:hidden;`;
  document.body.appendChild(probe);

  const slides = [];
  const allStageHtmls = [];
  let sumStageHeight = 0;

  try {
    CHAPTERS.forEach((ch, idx) => {
      const theme = sceneThemeForExport(idx, report);
      const cls = ['aw-stage', theme, privCls.trim()].filter(Boolean).join(' ');
      const bodyHtml = renderers[idx]();
      const stageHtml = `<section class="${cls}">
        <div class="aw-body">${bodyHtml}</div>
        <footer class="aw-foot">
          <span>${year} 微信记忆 · ${String(idx + 1).padStart(2, '0')} ${esc(ch.title)}${privTag}</span>
          <span>Stories in WX</span>
        </footer>
      </section>`;
      allStageHtmls.push(stageHtml);

      probe.innerHTML = stageHtml;
      const stgEl = probe.firstElementChild;
      if (stgEl) stgEl.style.minHeight = '0';
      const measured = stgEl ? Math.ceil(stgEl.getBoundingClientRect().height) : 760;
      const shotH = Math.max(580, measured + 44);
      sumStageHeight += measured;

      const cleanTitle = ch.title.replace(/[&\s/\\:*?"<>|]+/g, '').trim() || `第${idx + 1}幕`;
      slides.push({
        filename: `${String(idx + 1).padStart(2, '0')}_${cleanTitle}.png`,
        title: `${String(idx + 1).padStart(2, '0')} ${ch.title}`,
        html: stageHtml,
        width: canvasWidth,
        height: shotH,
        scale: 2.0,
        bg: sceneBgForExport(theme),
      });
    });
  } finally {
    probe.remove();
  }

  // 第 9 张：全部八幕纵向典藏长图
  const fullHeight = Math.min(15500, Math.max(2400, sumStageHeight + (CHAPTERS.length - 1) * 20 + 48));
  slides.push({
    filename: `09_${year}完整八幕典藏长图.png`,
    title: `${year} 完整八幕典藏长图`,
    html: `<div class="aw-shot-stack">${allStageHtmls.join('')}</div>`,
    width: canvasWidth,
    height: fullHeight,
    scale: fullHeight > 7200 ? 1.5 : 2.0,
    bg: '#eef3ef',
  });
  return slides;
}

export async function exportWrappedAnnualImagesZip(report, opts = {}) {
  const toast = (window.SX && window.SX.toast) ? window.SX.toast : () => {};
  if (!report || !report.wrapped) {
    toast('请先加载年度报告', true);
    return;
  }
  if (exportingZip) {
    toast('正在渲染年度报告高清图集，请稍候…');
    return;
  }
  exportingZip = true;
  const privacy = opts.privacy !== undefined ? !!opts.privacy : !!activePrivacyState;
  const btns = [
    document.getElementById('st-export-images'),
    document.getElementById('aw-btn-exp-img'),
  ].filter(Boolean);
  const origTexts = btns.map(b => b.textContent);
  btns.forEach(b => { b.disabled = true; b.textContent = '⏳ 渲染 9 张高清图中…'; });

  try {
    let cssText = '';
    try {
      const rc = await fetch('/pages/annual_wrapped.css', { cache: 'no-store' });
      if (rc.ok) cssText = await rc.text();
    } catch (_) { /* 忽略 */ }

    const slides = buildExportSlides(report, privacy);
    const resp = await fetch('/api/stats/annual/export-images', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        account: report.account || '',
        year: report.year,
        privacy,
        css: cssText,
        slides,
      }),
    });
    if (!resp.ok) {
      let msg = `导出失败 (HTTP ${resp.status})`;
      try {
        const j = await resp.json();
        if (j && j.error) msg = j.error;
      } catch (_) { /* 忽略 */ }
      throw new Error(msg);
    }
    const blob = await resp.blob();
    const cnt = resp.headers.get('X-Image-Count') || String(slides.length);
    const suffix = privacy ? '_隐私版' : '';
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `微信年度报告_${report.year}_高清图集${suffix}.zip`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 3000);
    const mb = (blob.size / (1024 * 1024)).toFixed(1);
    toast(`已导出 ${report.year} 高清图集 ZIP（含 ${cnt} 张 PNG，${mb} MB）`);
  } catch (e) {
    toast('导出图片集失败：' + (e.message || e), true);
  } finally {
    exportingZip = false;
    btns.forEach((b, i) => {
      if (b.isConnected) {
        b.disabled = false;
        b.textContent = origTexts[i] || '🖼️ 导出图片集';
      }
    });
  }
}
