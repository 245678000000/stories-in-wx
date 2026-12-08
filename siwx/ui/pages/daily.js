/* AI 群聊日报三栏工作台主控脚本（ES Module）。
 *
 * 职责：
 * 1. 左侧群聊列表 + 搜索 + 从聊天页 preset 自动定位；
 * 2. 中栏时间范围（今日/昨日/近7天/自定义）、7 类消息实时计数、6 模块开关、6 套版式选择；
 * 3. 右栏真实 4 阶段任务流水线轮询与本群历史归档；
 * 4. 定时自动日报配置面板与全账号历史归档视图；
 * 5. 沉浸式阅读弹层：6 套版式零重跑秒切 + 2x PNG 长图 + 离线 HTML + 复制 Markdown。
 */
import {
  REPORT_STYLES,
  buildSampleReport,
  copyPngImage,
  exportPngImage,
  exportStandaloneHtml,
  normalizeTemplateId,
  renderDailyTemplate,
} from './daily_templates.js?v=2026120808';

const { esc, fetchJSON, fmtListTs, copyText, toast, getAccount } = window.SX;

let account = null;
let meta = null;
let groups = [];
let allReports = [];
let groupReports = [];
let currentGroup = null;
let currentRange = 'today';
let previewData = null;
let previewSeq = 0;

let selectedTypes = new Set(['text', 'share', 'voice', 'image']);
let selectedSections = new Set(['topics', 'highlights', 'qa', 'resources', 'quotes', 'members']);
let selectedTemplate = 'editorial';
let selectedEngineValue = '';
let engineOptions = [];
let engineMenuDocHandler = null;

let activeTaskId = '';
let pollTimer = null;
let schedulePollTimer = null;
let scheduleState = null;
let pickedScheduleChats = new Set();

let viewerReport = null;
let viewerMarkdown = '';
let viewerTemplate = 'editorial';
let escKeyHandler = null;

function el(id) { return document.getElementById(id); }
function gone() { return !document.getElementById('dr-page'); }

function ensureReportStyleTag() {
  if (document.getElementById('dr-report-styles')) return;
  const st = document.createElement('style');
  st.id = 'dr-report-styles';
  st.textContent = REPORT_STYLES;
  document.head.appendChild(st);
}

function todayIso(offsetDays = 0) {
  const d = new Date(Date.now() + offsetDays * 86400000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

function fmtShortTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ` +
         `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function groupAvatar(username, display) {
  const s = String(display || username || '群').trim();
  const init = (Array.from(s)[0] || '群').toUpperCase();
  const src = `/api/chat/avatar?account=${encodeURIComponent(account)}&username=${encodeURIComponent(username)}`;
  return `<span class="dr-g-ava"><span>${esc(init)}</span><img loading="lazy" src="${esc(src)}" alt="" data-g-ava="1"></span>`;
}

function wireAvatarFallbacks(container) {
  container.querySelectorAll('img[data-g-ava], img[data-dr-ava]').forEach(img => {
    img.addEventListener('error', () => { img.remove(); }, { once: true });
  });
}

/* ── 顶栏子标签切换 ──────────────────────────────────────────────────── */

function switchTab(tabName) {
  el('dr-tabs')?.querySelectorAll('.dr-tab').forEach(btn => {
    const on = btn.dataset.tab === tabName;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  el('dr-panel-studio')?.classList.toggle('hidden', tabName !== 'studio');
  el('dr-panel-schedule')?.classList.toggle('hidden', tabName !== 'schedule');
  el('dr-panel-archive')?.classList.toggle('hidden', tabName !== 'archive');
  if (tabName === 'archive') loadAllReports();
  if (tabName === 'schedule') renderSchedulePanel();
}

function updateScheduleBanner() {
  const dot = el('dr-sched-dot');
  const hint = el('dr-sched-hint');
  if (!dot || !hint) return;
  const sc = scheduleState || {};
  const cnt = (sc.targets || []).length;
  if (sc.enabled && cnt > 0) {
    dot.classList.add('on');
    hint.textContent = `定时自动日报已开启：每日 ${sc.time || '22:00'} 静默归档 ${cnt} 个关注群聊。`;
  } else {
    dot.classList.remove('on');
    hint.textContent = '需要「定时日报」？可按每日固定时间自动总结重点群聊并本地归档。';
  }
}

/* ── 左侧群聊列表 ────────────────────────────────────────────────────── */

function renderGroupList(kw = '') {
  const box = el('dr-group-list');
  if (!box) return;
  const q = (kw || '').trim().toLowerCase();
  const list = q
    ? groups.filter(g => (g.display || '').toLowerCase().includes(q) || (g.username || '').toLowerCase().includes(q))
    : groups;
  el('dr-group-total').textContent = `${groups.length} 个群聊`;

  if (!list.length) {
    box.innerHTML = `<div class="dr-empty">${q ? '没有匹配的群聊' : '当前账号下暂无群聊记录'}</div>`;
    return;
  }

  box.innerHTML = list.map(g => {
    const on = currentGroup && currentGroup.username === g.username;
    const badge = g.report_count > 0 ? `<span class="dr-g-badge" title="已归档 ${g.report_count} 份日报">${g.report_count}</span>` : '';
    return `
      <button type="button" class="dr-group-item ${on ? 'active' : ''}" data-chat="${esc(g.username)}">
        ${groupAvatar(g.username, g.display)}
        <span class="dr-g-info">
          <b>${esc(g.display)}</b>
          <span>${esc(g.preview || (g.last_time ? fmtListTs(g.last_time) : '点击选择群聊'))}</span>
        </span>
        ${badge}
      </button>`;
  }).join('');

  wireAvatarFallbacks(box);
  box.querySelectorAll('.dr-group-item').forEach(btn => {
    btn.addEventListener('click', () => {
      const target = groups.find(x => x.username === btn.dataset.chat);
      if (target) selectGroup(target);
    });
  });
}

async function selectGroup(group) {
  currentGroup = group;
  renderGroupList(el('dr-group-search')?.value || '');
  el('dr-cur-title').textContent = '生成群聊日报';
  el('dr-cur-meta').textContent = `${group.display} · ${rangeLabelOf(currentRange)}`;
  el('dr-btn-generate').disabled = false;
  resetPipelineUI('等待开始');
  await Promise.all([refreshPreview(), loadGroupHistory()]);
  // 恢复该群正在运行中的任务（如有）
  try {
    const res = await fetchJSON(
      `/api/daily/task?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(group.username)}`
    );
    if (!gone() && res.task && res.task.status === 'running') {
      activeTaskId = res.task.task_id;
      renderPipeline(res.task);
      startPollingTask(activeTaskId);
    }
  } catch (e) { /* 忽略 */ }
}

function rangeLabelOf(mode) {
  if (mode === 'yesterday') return '昨日';
  if (mode === '7d') return '近 7 天';
  if (mode === 'custom') {
    const s = el('dr-start-date')?.value || '';
    const e = el('dr-end-date')?.value || s;
    return s ? (s === e ? s : `${s} 至 ${e}`) : '自定义';
  }
  return '今日';
}

/* ── 中栏：范围预览 + 7 类消息 + 6 模块 + 6 套版式模板 ────────────────── */

async function refreshPreview() {
  if (!currentGroup || !account) return;
  const seq = ++previewSeq;
  el('dr-cur-meta').textContent = `${currentGroup.display} · ${rangeLabelOf(currentRange)}`;
  el('dr-range-stat').textContent = '统计中…';

  const payload = {
    account,
    chat: currentGroup.username,
    range_mode: currentRange,
    start_date: currentRange === 'custom' ? (el('dr-start-date')?.value || '') : '',
    end_date: currentRange === 'custom' ? (el('dr-end-date')?.value || '') : '',
  };

  try {
    const data = await fetchJSON('/api/daily/preview', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (gone() || seq !== previewSeq) return;
    previewData = data;
    el('dr-range-stat').textContent = `${data.total || 0} 条消息`;
    el('dr-cur-meta').textContent = `${data.display} · ${data.date_info?.date_label || rangeLabelOf(currentRange)}`;
    const pills = el('dr-hero-pills');
    if (pills) {
      pills.innerHTML = data.total > 0
        ? `<span class="dr-h-pill">活跃 ${data.active_member_count || 0} 人</span>` +
          `<span class="dr-h-pill">高峰 ${esc(data.peak_hour_label || '暂无')}</span>` +
          (data.shared_link_count ? `<span class="dr-h-pill">链接 ${data.shared_link_count} 条</span>` : '')
        : '<span class="dr-h-pill muted">当前范围暂无消息，可切换昨日或近 7 天</span>';
    }
    renderTypeCards();
    updateGenerateButton();
  } catch (e) {
    if (gone() || seq !== previewSeq) return;
    previewData = null;
    el('dr-range-stat').textContent = '统计失败';
    toast(e.message || '读取群消息统计失败', true);
  }
}

function renderTypeCards() {
  const box = el('dr-type-grid');
  if (!box || !meta) return;
  const counts = (previewData && previewData.counts) || {};
  const vtx = (previewData && previewData.voice_transcribed) || 0;

  box.innerHTML = (meta.msg_types || []).map(item => {
    const checked = selectedTypes.has(item.key);
    const cnt = Number(counts[item.key] || 0);
    let desc = item.desc;
    if (item.key === 'voice' && cnt > 0) {
      desc = vtx > 0
        ? `已有 ${vtx}/${cnt} 条语音具备本地离线转写文本，将自动注入日报。`
        : '本时段语音尚未离线转写，仅按时长与发言统计纳入。';
    }
    return `
      <button type="button" class="dr-type-card ${checked ? 'on' : ''} ${cnt === 0 ? 'zero' : ''}" data-type="${esc(item.key)}" aria-pressed="${checked}">
        <span class="dr-check ${checked ? 'on' : ''}"></span>
        <span class="dr-type-body">
          <span class="dr-type-head">
            <b>${esc(item.label)}</b>
            <em class="dr-type-cnt">${cnt}</em>
          </span>
          <span class="dr-type-desc">${esc(desc)}</span>
        </span>
      </button>`;
  }).join('');

  box.querySelectorAll('.dr-type-card').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.type;
      if (selectedTypes.has(k)) {
        if (selectedTypes.size <= 1) {
          toast('请至少保留一种消息类型', true);
          return;
        }
        selectedTypes.delete(k);
      } else {
        selectedTypes.add(k);
      }
      renderTypeCards();
      updateGenerateButton();
    });
  });
}

function renderSectionCards() {
  const box = el('dr-section-grid');
  if (!box || !meta) return;
  box.innerHTML = (meta.sections || []).map(s => {
    const on = selectedSections.has(s.key);
    return `
      <button type="button" class="dr-sec-card ${on ? 'on' : ''}" data-sec="${esc(s.key)}" aria-pressed="${on}">
        <span class="dr-sec-ico">${on ? '✓' : '+'}</span>
        <span class="dr-sec-text">
          <b>${esc(s.label)}</b>
          <span>${esc(s.desc)}</span>
        </span>
      </button>`;
  }).join('');

  box.querySelectorAll('.dr-sec-card').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.sec;
      if (selectedSections.has(k)) {
        if (selectedSections.size <= 1) {
          toast('请至少勾选一个日报板块', true);
          return;
        }
        selectedSections.delete(k);
      } else {
        selectedSections.add(k);
      }
      renderSectionCards();
    });
  });
}

function tplThumbHtml(id) {
  if (id === 'slate-brief') {
    return `<div class="dr-thumb dark">
      <i class="t-bar slate-t"></i>
      <div class="t-dots"><span></span><span></span><span></span><span></span></div>
      <i class="t-line w80"></i><i class="t-line w60"></i>
    </div>`;
  }
  if (id === 'morning-paper') {
    return `<div class="dr-thumb paper">
      <i class="t-bar sepia"></i>
      <i class="t-line w80"></i>
      <div class="t-cols2"><span></span><span></span></div>
    </div>`;
  }
  if (id === 'desk-board') {
    return `<div class="dr-thumb wb">
      <i class="t-bar dark"></i>
      <div class="t-cols2w"><span></span><span></span></div>
    </div>`;
  }
  if (id === 'wechat-card') {
    return `<div class="dr-thumb feed">
      <i class="t-bar green"></i>
      <div class="t-msg"><em></em><i></i></div>
      <div class="t-msg"><em></em><i></i></div>
    </div>`;
  }
  return `<div class="dr-thumb editorial">
    <i class="t-bar dark"></i>
    <i class="t-line w90"></i>
    <i class="t-line w70"></i>
    <i class="t-bar soft"></i>
  </div>`;
}

function renderTemplateCards() {
  const box = el('dr-tpl-groups');
  if (!box || !meta) return;
  const tpls = meta.templates || [];
  const groupsDef = [
    { key: 'default', label: '推荐版式' },
    { key: 'mobile', label: '手机长图 · 400–420 PX（发群阅读）' },
    { key: 'desktop', label: '电脑宽屏 · 1120 PX（桌面阅读与归档）' },
  ];

  box.innerHTML = groupsDef.map(grp => {
    const items = tpls.filter(t => t.group === grp.key);
    if (!items.length) return '';
    return `
      <div class="dr-tpl-group">
        <div class="dr-tpl-glabel">${esc(grp.label)}</div>
        <div class="dr-tpl-list">
          ${items.map(t => {
            const on = selectedTemplate === t.id;
            return `
              <div class="dr-tpl-card ${on ? 'on' : ''}" data-tpl="${esc(t.id)}" role="radio" tabindex="0" aria-checked="${on}">
                <span class="dr-radio ${on ? 'on' : ''}"></span>
                ${tplThumbHtml(t.id)}
                <div class="dr-tpl-info">
                  <span class="dr-tpl-tag">${esc(t.tag)}</span>
                  <b>${esc(t.name)}</b>
                  <p>${esc(t.desc)}</p>
                </div>
                <button type="button" class="btn btn-sm dr-tpl-preview-btn" data-preview-tpl="${esc(t.id)}">预览样式</button>
              </div>`;
          }).join('')}
        </div>
      </div>`;
  }).join('');

  box.querySelectorAll('.dr-tpl-card').forEach(card => {
    const pick = () => {
      selectedTemplate = card.dataset.tpl;
      renderTemplateCards();
    };
    card.addEventListener('click', (ev) => {
      if (ev.target.closest('.dr-tpl-preview-btn')) return;
      pick();
    });
    card.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(); }
    });
  });

  box.querySelectorAll('.dr-tpl-preview-btn').forEach(btn => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      const tid = btn.dataset.previewTpl;
      if (groupReports.length > 0) {
        await openReportById(groupReports[0].id, tid);
      } else {
        openViewer(buildSampleReport(currentGroup?.display || '群聊版式预览'), '', tid);
      }
    });
  });
}

function closeEngineMenu() {
  const menu = el('dr-engine-menu');
  const trig = el('dr-engine-trigger');
  if (menu) menu.classList.add('hidden');
  if (trig) trig.setAttribute('aria-expanded', 'false');
  if (engineMenuDocHandler) {
    document.removeEventListener('pointerdown', engineMenuDocHandler, true);
    engineMenuDocHandler = null;
  }
}

function toggleEngineMenu() {
  const menu = el('dr-engine-menu');
  const trig = el('dr-engine-trigger');
  if (!menu || !trig) return;
  const willOpen = menu.classList.contains('hidden');
  if (!willOpen) { closeEngineMenu(); return; }
  menu.classList.remove('hidden');
  trig.setAttribute('aria-expanded', 'true');
  engineMenuDocHandler = (ev) => {
    const picker = el('dr-engine-picker');
    if (picker && !picker.contains(ev.target)) closeEngineMenu();
  };
  document.addEventListener('pointerdown', engineMenuDocHandler, true);
}

function updateEngineTriggerUI() {
  const dot = el('dr-engine-dot');
  const nameEl = el('dr-engine-name');
  const badgeEl = el('dr-engine-badge');
  const tip = el('dr-engine-tip');
  if (!nameEl) return;

  const cur = engineOptions.find(o => o.value === selectedEngineValue) || null;
  if (!cur) {
    nameEl.textContent = '未检测到可用模型';
    if (badgeEl) { badgeEl.textContent = ''; badgeEl.classList.add('hidden'); }
    dot?.classList.remove('ok');
    dot?.classList.add('warn');
    if (tip) tip.textContent = '点此展开重检或前往「AI 助手」配置';
    return;
  }

  nameEl.textContent = cur.title;
  if (badgeEl) {
    badgeEl.textContent = cur.badge;
    badgeEl.classList.toggle('hidden', !cur.badge);
  }
  dot?.classList.remove('warn');
  dot?.classList.add('ok');
  if (tip) tip.textContent = '配置正常 · 所选内容仅发往当前模型';
}

function renderEngineSelector() {
  const listEl = el('dr-engine-menu-list');
  if (!listEl || !meta) return;

  const eng = meta.engine || {};
  const cliList = eng.clis || eng.cli || [];
  const opts = [];
  cliList.forEach(c => {
    if (!c.available) return;
    const cid = String(c.id || '');
    const models = Array.isArray(c.models) ? c.models.filter(Boolean) : [];
    const defModel = String(c.model || c.default_model || '');
    if (c.cli_type === 'ollama' && models.length) {
      models.slice(0, 12).forEach(m => {
        opts.push({
          value: `${cid}|${m}`,
          engine_id: cid,
          model: m,
          group: 'cli',
          title: `${c.name} · ${m}`,
          badge: '本机离线',
          sub: 'Ollama 本地模型',
        });
      });
    } else {
      opts.push({
        value: `${cid}|${defModel}`,
        engine_id: cid,
        model: defModel,
        group: 'cli',
        title: defModel ? `${c.name} · ${defModel}` : c.name,
        badge: '本机 CLI',
        sub: c.version ? String(c.version).slice(0, 32) : '免密调用本机命令行',
      });
    }
  });
  (eng.providers || []).forEach(p => {
    const pid = String(p.id || '');
    const pModel = String(p.model || '');
    opts.push({
      value: `${pid}|${pModel}`,
      engine_id: pid,
      model: pModel,
      group: 'api',
      title: pModel ? `${p.name} · ${pModel}` : p.name,
      badge: 'API',
      sub: p.protocol || 'HTTP API',
    });
  });

  engineOptions = opts;
  if (!opts.length) {
    selectedEngineValue = '';
    listEl.innerHTML = '<div class="dr-em-empty">暂未检测到可用模型，请先重检或前往「AI 助手」配置</div>';
    updateEngineTriggerUI();
    return;
  }

  const activeKey = `${eng.active_id || ''}|${eng.active_model || ''}`;
  const exact = opts.find(o => o.value === selectedEngineValue)
    || opts.find(o => o.value === activeKey)
    || opts.find(o => o.engine_id === eng.active_id)
    || opts[0];
  selectedEngineValue = exact.value;

  const cliOpts = opts.filter(o => o.group === 'cli');
  const apiOpts = opts.filter(o => o.group === 'api');
  const renderGroup = (title, items) => {
    if (!items.length) return '';
    return `<div class="dr-em-group">${esc(title)}</div>` + items.map(o => {
      const on = o.value === selectedEngineValue;
      return `
        <button type="button" class="dr-em-item ${on ? 'on' : ''}" data-eng-val="${esc(o.value)}" role="option" aria-selected="${on}">
          <span class="dr-em-main">
            <b>${esc(o.title)}</b>
            <span>${esc(o.sub)}</span>
          </span>
          <span class="dr-em-check" aria-hidden="true">${on ? '✓' : ''}</span>
        </button>`;
    }).join('');
  };

  listEl.innerHTML = renderGroup('本机免密 CLI', cliOpts) + renderGroup('自定义 / 导入 API', apiOpts);
  listEl.querySelectorAll('.dr-em-item').forEach(btn => {
    btn.addEventListener('click', () => {
      selectedEngineValue = btn.dataset.engVal || '';
      renderEngineSelector();
      updateGenerateButton();
      closeEngineMenu();
    });
  });
  updateEngineTriggerUI();
}

async function refreshEngineDetection() {
  const btn = el('dr-engine-refresh');
  if (btn) { btn.disabled = true; btn.textContent = '检测中…'; }
  try {
    const mRes = await fetchJSON('/api/daily/meta?refresh=1');
    if (gone()) return;
    meta = mRes;
    renderEngineSelector();
    updateGenerateButton();
    const n = (mRes.engine?.clis || []).filter(c => c.available).length;
    toast(`检测完成：发现 ${n} 个本机 CLI 引擎`);
  } catch (e) {
    toast('刷新模型检测失败：' + (e.message || e), true);
  } finally {
    if (!gone() && btn) { btn.disabled = false; btn.textContent = '重新检测本机 CLI'; }
  }
}

function parsedEngineSelection() {
  if (!selectedEngineValue) return { engine_id: '', model: '' };
  const idx = selectedEngineValue.indexOf('|');
  if (idx === -1) return { engine_id: selectedEngineValue, model: '' };
  return {
    engine_id: selectedEngineValue.slice(0, idx),
    model: selectedEngineValue.slice(idx + 1),
  };
}

function updateGenerateButton() {
  const btn = el('dr-btn-generate');
  if (!btn) return;
  const counts = (previewData && previewData.counts) || {};
  const selectedTotal = [...selectedTypes].reduce((acc, k) => acc + Number(counts[k] || 0), 0);
  const running = Boolean(activeTaskId && pollTimer);
  btn.disabled = running || !currentGroup || !selectedEngineValue || selectedTotal <= 0;
  if (running) {
    btn.textContent = '生成中…';
  } else if (previewData && selectedTotal <= 0) {
    btn.textContent = '当前范围无可选消息';
  } else {
    btn.textContent = '开始生成日报';
  }
}

/* ── 右栏：4 阶段任务流水线 & 本群历史 ────────────────────────────────── */

function resetPipelineUI(subText = '等待开始') {
  el('dr-task-status-sub').textContent = subText;
  const defs = [
    ['read', '读取并筛选聊天记录'],
    ['prepare', '整理日报输入'],
    ['generate', '调用模型生成内容'],
    ['archive', '渲染并归档结果'],
  ];
  const ul = el('dr-pipeline');
  if (!ul) return;
  ul.innerHTML = defs.map(([k, label]) => `
    <li class="dr-stage pending" data-stage="${k}">
      <span class="dr-stage-ico"></span>
      <div class="dr-stage-body"><b>${label}</b><span>等待中</span></div>
    </li>`).join('');
}

function renderPipeline(task) {
  if (!task) return;
  const statusMap = {
    running: '生成进行中…',
    done: '日报生成完成',
    error: '生成失败',
  };
  el('dr-task-status-sub').textContent = statusMap[task.status] || '等待开始';
  const ul = el('dr-pipeline');
  if (!ul) return;
  ul.innerHTML = (task.stages || []).map(st => {
    const msTxt = st.ms ? ` · ${(st.ms / 1000).toFixed(st.ms >= 1000 ? 1 : 2)}s` : '';
    const icon = st.status === 'done' ? '✓' : (st.status === 'error' ? '!' : '');
    return `
      <li class="dr-stage ${esc(st.status)}" data-stage="${esc(st.key)}">
        <span class="dr-stage-ico">${icon}</span>
        <div class="dr-stage-body">
          <b>${esc(st.label)}</b>
          <span>${esc(st.detail || '')}${esc(msTxt)}</span>
        </div>
      </li>`;
  }).join('');
}

function stopPollingTask() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

function startPollingTask(taskId) {
  stopPollingTask();
  updateGenerateButton();
  pollTimer = setInterval(async () => {
    if (gone()) { stopPollingTask(); return; }
    try {
      const res = await fetchJSON(`/api/daily/task?task_id=${encodeURIComponent(taskId)}`);
      if (gone()) return;
      const t = res.task;
      if (!t) { stopPollingTask(); activeTaskId = ''; updateGenerateButton(); return; }
      renderPipeline(t);
      if (t.status === 'done') {
        stopPollingTask();
        activeTaskId = '';
        updateGenerateButton();
        toast('群聊日报生成完成并已归档');
        await Promise.all([loadGroupHistory(), loadAllReports(), refreshGroupCounts()]);
        if (t.report_id) {
          await openReportById(t.report_id, selectedTemplate);
        }
      } else if (t.status === 'error') {
        stopPollingTask();
        activeTaskId = '';
        updateGenerateButton();
        toast(t.error || '群聊日报生成失败', true);
      }
    } catch (e) {
      // 网络瞬时抖动忽略，下一次继续
    }
  }, 650);
}

async function startGenerate() {
  if (!currentGroup || !account) return;
  const eng = parsedEngineSelection();
  if (!eng.engine_id) {
    toast('请先在「AI 助手」页面配置至少一个可用 AI 引擎', true);
    return;
  }

  const body = {
    account,
    chat: currentGroup.username,
    range_mode: currentRange,
    start_date: currentRange === 'custom' ? (el('dr-start-date')?.value || '') : '',
    end_date: currentRange === 'custom' ? (el('dr-end-date')?.value || '') : '',
    include_types: [...selectedTypes],
    sections: [...selectedSections],
    template_id: selectedTemplate,
    engine_id: eng.engine_id,
    model: eng.model,
    extra_focus: (el('dr-extra-focus')?.value || '').trim(),
  };

  el('dr-btn-generate').disabled = true;
  el('dr-btn-generate').textContent = '启动中…';
  try {
    const res = await fetchJSON('/api/daily/generate', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (gone()) return;
    activeTaskId = res.task.task_id;
    renderPipeline(res.task);
    startPollingTask(activeTaskId);
  } catch (e) {
    if (!gone()) {
      toast(e.message || '启动日报生成失败', true);
      updateGenerateButton();
    }
  }
}

async function loadGroupHistory() {
  if (!account || !currentGroup) return;
  try {
    const res = await fetchJSON(
      `/api/daily/reports?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(currentGroup.username)}&limit=15`
    );
    if (gone()) return;
    groupReports = res.reports || [];
    el('dr-rh-count').textContent = `${groupReports.length} 份`;
    el('dr-btn-view').disabled = groupReports.length === 0;

    const listEl = el('dr-rh-list');
    if (!groupReports.length) {
      listEl.innerHTML = '<div class="dr-empty-sm">本群尚未生成过日报</div>';
      return;
    }
    listEl.innerHTML = groupReports.map(r => `
      <button type="button" class="dr-rh-item" data-rid="${esc(r.id)}">
        <b>${esc(r.headline || r.date_label || '群聊日报')}</b>
        <span>${esc(r.date_label || r.range_label)} · ${r.total || 0} 条 · ${r.source === 'schedule' ? '定时' : '手动'}</span>
      </button>`).join('');

    listEl.querySelectorAll('.dr-rh-item').forEach(btn => {
      btn.addEventListener('click', () => openReportById(btn.dataset.rid));
    });
  } catch (e) { /* 忽略 */ }
}

async function refreshGroupCounts() {
  if (!account) return;
  try {
    const res = await fetchJSON(`/api/daily/groups?account=${encodeURIComponent(account)}`);
    if (gone()) return;
    groups = res.groups || [];
    renderGroupList(el('dr-group-search')?.value || '');
  } catch (e) { /* 忽略 */ }
}

/* ── 沉浸式日报阅读弹窗 & 6 套版式切换 & 导出 ─────────────────────────── */

async function openReportById(reportId, overrideTemplateId = '') {
  try {
    const res = await fetchJSON(
      `/api/daily/report/${encodeURIComponent(reportId)}?account=${encodeURIComponent(account)}`
    );
    if (gone()) return;
    const tid = normalizeTemplateId(overrideTemplateId || res.report?.template_id || selectedTemplate);
    openViewer(res.report, res.markdown || '', tid);
  } catch (e) {
    toast(e.message || '读取日报详情失败', true);
  }
}

function openViewer(report, markdown, templateId) {
  viewerReport = report;
  viewerMarkdown = markdown || '';
  viewerTemplate = normalizeTemplateId(templateId || report?.template_id || selectedTemplate);

  el('dr-v-title').textContent = `${report?.display || '群聊日报'}${report?.is_sample ? '（样式预览）' : ''}`;
  el('dr-v-sub').textContent = `${report?.date_info?.date_label || ''} · ${report?.stats?.total || 0} 条消息`;

  renderViewerTplSelect();
  renderViewerCanvas();

  el('dr-viewer-modal').classList.remove('hidden');
  if (!escKeyHandler) {
    escKeyHandler = (ev) => {
      if (ev.key === 'Escape') closeViewer();
    };
    document.addEventListener('keydown', escKeyHandler);
  }
}

function closeViewer() {
  el('dr-viewer-modal')?.classList.add('hidden');
  if (escKeyHandler) {
    document.removeEventListener('keydown', escKeyHandler);
    escKeyHandler = null;
  }
}

function renderViewerTplSelect() {
  const sel = el('dr-v-tpl-select');
  if (!sel || !meta) return;
  sel.innerHTML = (meta.templates || []).map(t =>
    `<option value="${esc(t.id)}">${esc(t.name)}</option>`
  ).join('');
  sel.value = viewerTemplate;
}

function renderViewerCanvas() {
  const canvas = el('dr-viewer-canvas');
  if (!canvas || !viewerReport) return;
  canvas.innerHTML = renderDailyTemplate(viewerReport, viewerTemplate);
  wireAvatarFallbacks(canvas);
  const stage = el('dr-viewer-stage');
  if (stage) {
    stage.classList.toggle('dark-stage', viewerTemplate === 'slate-brief');
    stage.scrollTop = 0;
  }
}

/* ── 定时自动日报配置面板 ─────────────────────────────────────────────── */

function renderSchedulePanel() {
  const sc = scheduleState || {};
  el('dr-sc-enabled').checked = !!sc.enabled;
  el('dr-sc-time').value = sc.time || '22:00';
  el('dr-sc-range').value = sc.range_mode || 'today';
  el('dr-sc-min').value = String(sc.min_messages || 5);
  el('dr-sc-last').textContent = sc.last_message
    ? `${sc.last_message}${sc.last_run_ts ? '（' + fmtShortTime(sc.last_run_ts) + '）' : ''}`
    : '尚未执行';

  const tplSel = el('dr-sc-tpl');
  if (tplSel && meta) {
    tplSel.innerHTML = (meta.templates || []).map(t =>
      `<option value="${esc(t.id)}">${esc(t.name)}（${esc(t.tag)}）</option>`
    ).join('');
    tplSel.value = normalizeTemplateId(sc.template_id || 'editorial');
  }

  pickedScheduleChats = new Set(
    (sc.targets || []).filter(t => t.account === account).map(t => t.chat)
  );
  renderScheduleTargets(el('dr-sc-search')?.value || '');
}

function renderScheduleTargets(kw = '') {
  const box = el('dr-sc-targets');
  if (!box) return;
  const q = (kw || '').trim().toLowerCase();
  const list = q ? groups.filter(g => (g.display || '').toLowerCase().includes(q)) : groups;
  el('dr-sc-picked-cnt').textContent = String(pickedScheduleChats.size);

  if (!list.length) {
    box.innerHTML = '<div class="dr-empty-sm">没有可选群聊</div>';
    return;
  }

  box.innerHTML = list.map(g => {
    const on = pickedScheduleChats.has(g.username);
    return `
      <label class="dr-sc-row ${on ? 'on' : ''}">
        <input type="checkbox" data-sc-chat="${esc(g.username)}" ${on ? 'checked' : ''}>
        ${groupAvatar(g.username, g.display)}
        <span class="dr-sc-name">${esc(g.display)}</span>
        <span class="dr-sc-tm">${g.last_time ? fmtListTs(g.last_time) : ''}</span>
      </label>`;
  }).join('');

  wireAvatarFallbacks(box);
  box.querySelectorAll('input[data-sc-chat]').forEach(chk => {
    chk.addEventListener('change', () => {
      const ch = chk.dataset.scChat;
      if (chk.checked) {
        if (pickedScheduleChats.size >= 20) {
          chk.checked = false;
          toast('定时日报最多勾选 20 个群聊', true);
          return;
        }
        pickedScheduleChats.add(ch);
      } else {
        pickedScheduleChats.delete(ch);
      }
      chk.closest('.dr-sc-row')?.classList.toggle('on', chk.checked);
      el('dr-sc-picked-cnt').textContent = String(pickedScheduleChats.size);
    });
  });
}

async function saveScheduleConfig() {
  // 保留其他账号已勾选的群聊，合并当前账号的勾选结果
  const others = ((scheduleState && scheduleState.targets) || []).filter(t => t.account !== account);
  const mine = [...pickedScheduleChats].map(ch => {
    const g = groups.find(x => x.username === ch);
    return { account, chat: ch, display: g ? g.display : ch };
  });
  const eng = parsedEngineSelection();

  const payload = {
    enabled: el('dr-sc-enabled').checked,
    time: el('dr-sc-time').value || '22:00',
    range_mode: el('dr-sc-range').value || 'today',
    template_id: el('dr-sc-tpl').value || 'editorial',
    min_messages: Number(el('dr-sc-min').value) || 5,
    include_types: [...selectedTypes],
    sections: [...selectedSections],
    targets: [...others, ...mine],
    engine_id: eng.engine_id,
    model: eng.model,
  };

  try {
    scheduleState = await fetchJSON('/api/daily/schedule', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    });
    updateScheduleBanner();
    renderSchedulePanel();
    toast('定时自动日报配置已保存');
  } catch (e) {
    toast(e.message || '保存配置失败', true);
  }
}

async function runScheduleNow() {
  await saveScheduleConfig();
  try {
    const res = await fetchJSON('/api/daily/schedule/run', { method: 'POST' });
    toast(res.message || '后台批次已启动');
    if (schedulePollTimer) clearInterval(schedulePollTimer);
    schedulePollTimer = setInterval(async () => {
      if (gone()) { clearInterval(schedulePollTimer); schedulePollTimer = null; return; }
      try {
        const sc = await fetchJSON('/api/daily/schedule');
        scheduleState = sc;
        el('dr-sc-last').textContent = sc.running
          ? '后台正在依次为关注群聊生成并归档…'
          : `${sc.last_message || ''}${sc.last_run_ts ? '（' + fmtShortTime(sc.last_run_ts) + '）' : ''}`;
        if (!sc.running) {
          clearInterval(schedulePollTimer);
          schedulePollTimer = null;
          toast(sc.last_message || '定时批次执行完成', sc.last_ok === false);
          loadAllReports();
          refreshGroupCounts();
        }
      } catch (e) { /* 忽略 */ }
    }, 1500);
  } catch (e) {
    toast(e.message || '试跑启动失败', true);
  }
}

/* ── 全账号历史归档视图 ───────────────────────────────────────────────── */

async function loadAllReports() {
  if (!account) return;
  try {
    const res = await fetchJSON(`/api/daily/reports?account=${encodeURIComponent(account)}&limit=100`);
    if (gone()) return;
    allReports = res.reports || [];
    const badge = el('dr-archive-badge');
    if (badge) badge.textContent = String(allReports.length);
    renderArchiveGrid(el('dr-archive-search')?.value || '');
  } catch (e) { /* 忽略 */ }
}

function renderArchiveGrid(kw = '') {
  const grid = el('dr-archive-grid');
  if (!grid) return;
  const q = (kw || '').trim().toLowerCase();
  const list = q
    ? allReports.filter(r =>
        (r.display || '').toLowerCase().includes(q) ||
        (r.headline || '').toLowerCase().includes(q) ||
        (r.date_label || '').toLowerCase().includes(q)
      )
    : allReports;

  if (!list.length) {
    grid.innerHTML = `<div class="dr-empty">${q ? '没有匹配的历史日报' : '还没有生成过群聊日报，去「今日日报」挑一个群试试吧'}</div>`;
    return;
  }

  const tplName = (id) => {
    const nid = normalizeTemplateId(id);
    return ((meta?.templates || []).find(t => t.id === nid)?.name) || '极简刊物';
  };
  grid.innerHTML = list.map(r => `
    <article class="dr-ar-card" data-rid="${esc(r.id)}">
      <div class="dr-ar-head">
        ${groupAvatar(r.chat, r.display)}
        <div class="dr-ar-meta">
          <b>${esc(r.display || '群聊')}</b>
          <span>${esc(r.date_label || r.range_label)}</span>
        </div>
        <span class="dr-ar-src ${r.source === 'schedule' ? 'auto' : ''}">${r.source === 'schedule' ? '定时' : '手动'}</span>
      </div>
      <h4 class="dr-ar-title">${esc(r.headline || '群聊日报')}</h4>
      <div class="dr-ar-stats">
        <span>${r.total || 0} 条消息</span>
        <span>${r.active_member_count || 0} 位成员</span>
        <span>${esc(tplName(r.template_id))}</span>
      </div>
      <div class="dr-ar-foot">
        <span class="dim">${fmtShortTime(r.created_at)}</span>
        <div class="dr-ar-ops">
          <button type="button" class="btn btn-sm" data-open-rid="${esc(r.id)}">阅读与导出</button>
          <button type="button" class="btn btn-sm dr-btn-del" data-del-rid="${esc(r.id)}">删除</button>
        </div>
      </div>
    </article>`).join('');

  wireAvatarFallbacks(grid);
  grid.querySelectorAll('[data-open-rid]').forEach(btn => {
    btn.addEventListener('click', () => openReportById(btn.dataset.openRid));
  });
  grid.querySelectorAll('[data-del-rid]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const rid = btn.dataset.delRid;
      try {
        await fetchJSON(`/api/daily/report/${encodeURIComponent(rid)}?account=${encodeURIComponent(account)}`, {
          method: 'DELETE',
        });
        toast('已删除该份归档日报');
        await Promise.all([loadAllReports(), loadGroupHistory(), refreshGroupCounts()]);
      } catch (e) {
        toast(e.message || '删除失败', true);
      }
    });
  });
}

/* ── 页面生命周期 init / destroy ─────────────────────────────────────── */

export async function init() {
  ensureReportStyleTag();
  account = getAccount();
  if (!account) {
    el('dr-group-list').innerHTML = '<div class="dr-empty">请先在左侧账号卡完成微信数据解密</div>';
    return;
  }

  // 默认初始化自定义日期控件为今天
  if (el('dr-start-date')) el('dr-start-date').value = todayIso(0);
  if (el('dr-end-date')) el('dr-end-date').value = todayIso(0);

  // 绑定顶栏标签与引导按钮
  el('dr-tabs')?.querySelectorAll('.dr-tab').forEach(btn => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });
  el('dr-go-sched')?.addEventListener('click', () => switchTab('schedule'));

  // 左侧群搜索
  el('dr-group-search')?.addEventListener('input', (e) => renderGroupList(e.target.value));

  // 总结范围切换
  el('dr-range-seg')?.querySelectorAll('.dr-seg').forEach(btn => {
    btn.addEventListener('click', () => {
      currentRange = btn.dataset.range;
      el('dr-range-seg').querySelectorAll('.dr-seg').forEach(b => b.classList.toggle('active', b === btn));
      el('dr-custom-dates')?.classList.toggle('hidden', currentRange !== 'custom');
      refreshPreview();
    });
  });
  el('dr-apply-dates')?.addEventListener('click', refreshPreview);
  el('dr-start-date')?.addEventListener('change', () => { if (currentRange === 'custom') refreshPreview(); });
  el('dr-end-date')?.addEventListener('change', () => { if (currentRange === 'custom') refreshPreview(); });

  // 底部引擎与按钮
  el('dr-engine-trigger')?.addEventListener('click', toggleEngineMenu);
  el('dr-engine-refresh')?.addEventListener('click', refreshEngineDetection);
  el('dr-btn-generate')?.addEventListener('click', startGenerate);
  el('dr-btn-view')?.addEventListener('click', () => {
    if (groupReports.length > 0) {
      openReportById(groupReports[0].id);
    } else {
      toast('本群尚未生成过日报', true);
    }
  });

  // 定时自动化与归档事件
  el('dr-sc-search')?.addEventListener('input', (e) => renderScheduleTargets(e.target.value));
  el('dr-sc-save')?.addEventListener('click', saveScheduleConfig);
  el('dr-sc-run-now')?.addEventListener('click', runScheduleNow);
  el('dr-archive-search')?.addEventListener('input', (e) => renderArchiveGrid(e.target.value));
  el('dr-archive-refresh')?.addEventListener('click', loadAllReports);

  // 弹窗交互
  el('dr-v-close')?.addEventListener('click', closeViewer);
  el('dr-viewer-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('dr-viewer-modal')) closeViewer();
  });
  el('dr-v-tpl-select')?.addEventListener('change', async (ev) => {
    viewerTemplate = normalizeTemplateId(ev.target.value);
    renderViewerCanvas();
    if (viewerReport && !viewerReport.is_sample && viewerReport.id) {
      try {
        await fetchJSON(`/api/daily/report/${encodeURIComponent(viewerReport.id)}/template`, {
          method: 'PATCH',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ account, template_id: viewerTemplate }),
        });
      } catch (e) { /* 静默持久化偏好 */ }
    }
  });
  el('dr-v-copy-img')?.addEventListener('click', async () => {
    if (!viewerReport) return;
    const btn = el('dr-v-copy-img');
    const oldTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = '复制中…';
    try {
      const res = await copyPngImage(viewerReport, viewerTemplate, el('dr-viewer-canvas'));
      toast(res.message || '高清长图已复制到剪贴板，切回微信直接粘贴即可');
    } catch (e) {
      toast(e.message || '复制长图失败', true);
    } finally {
      if (!gone()) {
        btn.disabled = false;
        btn.textContent = oldTxt;
      }
    }
  });
  el('dr-v-md')?.addEventListener('click', async () => {
    if (!viewerReport) return;
    if (!viewerMarkdown && viewerReport.is_sample) {
      toast('样式预览仅用于查看排版效果，生成真实日报后即可复制 Markdown');
      return;
    }
    await copyText(viewerMarkdown);
    toast('已复制完整日报 Markdown');
  });
  el('dr-v-html')?.addEventListener('click', async () => {
    if (!viewerReport) return;
    const btn = el('dr-v-html');
    btn.disabled = true;
    try {
      await exportStandaloneHtml(viewerReport, viewerTemplate, el('dr-viewer-canvas'));
      toast('已导出独立离线 HTML 日报');
    } catch (e) {
      toast('导出 HTML 失败：' + (e.message || e), true);
    } finally {
      if (!gone()) btn.disabled = false;
    }
  });
  el('dr-v-png')?.addEventListener('click', async () => {
    if (!viewerReport) return;
    const btn = el('dr-v-png');
    const oldTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = '渲染中…';
    try {
      await exportPngImage(viewerReport, viewerTemplate, el('dr-viewer-canvas'));
      toast('高清 PNG 长图已开始下载');
    } catch (e) {
      toast(e.message || '保存 PNG 失败，请改用「导出 HTML」', true);
    } finally {
      if (!gone()) {
        btn.disabled = false;
        btn.textContent = oldTxt;
      }
    }
  });

  // 并行加载元数据、群列表与全账号归档
  try {
    const [mRes, gRes] = await Promise.all([
      fetchJSON('/api/daily/meta'),
      fetchJSON(`/api/daily/groups?account=${encodeURIComponent(account)}`),
    ]);
    if (gone()) return;
    meta = mRes;
    scheduleState = mRes.schedule || {};
    groups = gRes.groups || [];
    updateScheduleBanner();
    renderEngineSelector();
    renderSectionCards();
    renderTemplateCards();
    renderTypeCards();
    renderGroupList('');
    loadAllReports();

    // 检查是否由聊天页点击「✨ 生成 AI 日报」跳转而来
    let preset = null;
    try {
      const raw = sessionStorage.getItem('siwx-daily-preset');
      if (raw) {
        sessionStorage.removeItem('siwx-daily-preset');
        preset = JSON.parse(raw);
      }
    } catch (e) { preset = null; }

    let initialGroup = null;
    if (preset && preset.chat) {
      initialGroup = groups.find(g => g.username === preset.chat) || null;
    }
    if (!initialGroup && groups.length > 0) {
      initialGroup = groups[0];
    }
    if (initialGroup) {
      await selectGroup(initialGroup);
      const activeBtn = el('dr-group-list')?.querySelector('.dr-group-item.active');
      activeBtn?.scrollIntoView({ block: 'nearest' });
    }
  } catch (e) {
    if (!gone()) {
      el('dr-group-list').innerHTML = `<div class="dr-empty">加载失败：${esc(e.message || e)}</div>`;
      toast('群聊日报初始化失败：' + (e.message || e), true);
    }
  }
}

export function destroy() {
  stopPollingTask();
  closeEngineMenu();
  if (schedulePollTimer) { clearInterval(schedulePollTimer); schedulePollTimer = null; }
  if (escKeyHandler) { document.removeEventListener('keydown', escKeyHandler); escKeyHandler = null; }
}
