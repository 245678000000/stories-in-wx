/* Agent 接入页 —— 微信机器人（Agent Hub） + Reader Skill + MCP stdio 服务器 */
const { esc, fetchJSON, copyText, toast } = window.SX;

function el(id) { return document.getElementById(id); }

const TOOL_LABELS = {
  recent_messages: '最近消息',
  list_chats: '会话列表',
  read_chat: '读取聊天',
  search_messages: '全文搜索',
  group_members: '群成员',
  pay_summary: '消费账本',
  contact_anomalies: '被删排查',
  recent_moments: '朋友圈',
  generate_group_daily_image: '群聊日报图',
};

let pollTimer = null;
let hubPollTimer = null;
let qrPollTimer = null;
let destroyed = false;   // 存活哨兵：切页后拦截未完成的异步回调
let activeTab = 'hub';
let skillOverview = null;
let selectedTargetId = 'claude';

let hubStatus = null;
let hubLogsCache = [];
let hubQrToken = '';
let hubQrActive = false;
let hubAsking = false;

let fetchMcpLogsNow = null;

function currentAccount() {
  return (window.SX && typeof window.SX.getAccount === 'function' ? window.SX.getAccount() : '') || '';
}

function fmtRelativeTs(ts) {
  const n = Number(ts || 0);
  if (!n) return '—';
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - n);
  if (diff < 10) return '刚刚';
  if (diff < 60) return `${diff} 秒前`;
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  const d = new Date(n * 1000);
  const pad2 = v => String(v).padStart(2, '0');
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function stopQrPoll() {
  if (qrPollTimer) {
    clearInterval(qrPollTimer);
    qrPollTimer = null;
  }
}

function switchTab(tab) {
  activeTab = (tab === 'skill' || tab === 'mcp') ? tab : 'hub';
  ['hub', 'skill', 'mcp'].forEach(k => {
    const on = activeTab === k;
    el(`ag-tab-${k}`)?.classList.toggle('on', on);
    el(`ag-tab-${k}`)?.setAttribute('aria-selected', on ? 'true' : 'false');
    el(`ag-pane-${k}`)?.classList.toggle('hidden', !on);
  });

  // 顶栏右侧操作随模式切换，保持界面清爽
  const isSkill = activeTab === 'skill';
  el('hub-running-pill')?.classList.toggle('hidden', isSkill);
  el('sk-preview-btn')?.classList.toggle('hidden', !isSkill);
  el('sk-copy-top-btn')?.classList.toggle('hidden', !isSkill);

  if (activeTab !== 'hub') {
    stopQrPoll();
  } else {
    refreshHubAll();
  }
  if (activeTab === 'mcp' && typeof fetchMcpLogsNow === 'function') {
    fetchMcpLogsNow();
  }
}

// ════════════════════════════════════════════════════════════════
// 模块 A：微信机器人（Agent Hub）
// ════════════════════════════════════════════════════════════════

function renderHubStatus(st) {
  if (destroyed || !st) return;
  hubStatus = st;

  // 顶栏运行状态徽标
  const runPill = el('hub-running-pill');
  const runTxt = el('hub-running-txt');
  if (runPill) runPill.classList.toggle('warn', !st.hub_running);
  if (runTxt) runTxt.textContent = st.hub_running ? 'Agent Hub 运行中' : 'Agent Hub 未启动';

  // Tab 角标与左卡连接状态胶囊
  const tabBadge = el('ag-hub-badge');
  const connPill = el('hub-conn-pill');
  const connTxt = el('hub-conn-txt');
  const connected = !!st.connected;

  if (tabBadge) {
    tabBadge.textContent = connected ? '已连接' : (hubQrActive ? '待扫码' : '未连接');
    tabBadge.classList.toggle('on', connected);
  }
  if (connPill) {
    connPill.classList.toggle('on', connected);
    connPill.classList.toggle('wait', !connected && hubQrActive);
  }
  if (connTxt) {
    connTxt.textContent = connected ? '已连接' : (hubQrActive ? '等待扫码' : '未连接');
  }

  // 左卡三态切换
  const idleEl = el('hub-state-idle');
  const qrEl = el('hub-state-qr');
  const okEl = el('hub-state-connected');
  if (connected) {
    hubQrActive = false;
    stopQrPoll();
    idleEl?.classList.add('hidden');
    qrEl?.classList.add('hidden');
    okEl?.classList.remove('hidden');

    if (el('hub-meta-acc')) el('hub-meta-acc').textContent = st.account || currentAccount() || '自动选择';
    if (el('hub-meta-bot')) el('hub-meta-bot').textContent = st.bot_id || st.user_id || '已绑定微信通道';
    if (el('hub-meta-poll')) el('hub-meta-poll').textContent = st.last_poll_at ? fmtRelativeTs(st.last_poll_at) : '连接中…';
    if (el('hub-meta-msg')) el('hub-meta-msg').textContent = st.last_msg_at ? fmtRelativeTs(st.last_msg_at) : '暂无新提问';

    const errTip = el('hub-last-err');
    if (errTip) {
      if (st.last_error) {
        errTip.textContent = `最近通道提示：${st.last_error}`;
        errTip.classList.remove('hidden');
      } else {
        errTip.classList.add('hidden');
      }
    }
  } else if (hubQrActive) {
    idleEl?.classList.add('hidden');
    qrEl?.classList.remove('hidden');
    okEl?.classList.add('hidden');
  } else {
    idleEl?.classList.remove('hidden');
    qrEl?.classList.add('hidden');
    okEl?.classList.add('hidden');
  }

  // 右卡 6 项实时状态自检
  const aiDot = el('hub-ck-ai-dot');
  const aiTxt = el('hub-ck-ai-txt');
  if (aiDot) {
    aiDot.classList.toggle('ok', !!st.ai_ready);
    aiDot.classList.toggle('warn', !st.ai_ready);
  }
  if (aiTxt) {
    if (st.ai_ready) {
      aiTxt.textContent = `使用已配置 AI 理解自然语言（${st.ai_name || '已就绪'}）`;
    } else {
      aiTxt.innerHTML = '尚未配置 AI 引擎（当前启用本地规则直答）<a class="hub-inline-link" href="#/ai">去配置</a>';
    }
  }

  const dbDot = el('hub-ck-db-dot');
  const dbTxt = el('hub-ck-db-txt');
  if (dbDot) {
    dbDot.classList.toggle('ok', !!st.db_ready);
    dbDot.classList.toggle('warn', !st.db_ready);
  }
  if (dbTxt) {
    dbTxt.textContent = st.db_ready
      ? `微信数据库：可查询（${st.accounts_count || 1} 个已解密账号）`
      : '微信数据库：暂未检测到已解密账号';
  }
}

async function fetchHubStatus() {
  if (destroyed) return;
  const acc = currentAccount();
  const qs = acc ? `?account=${encodeURIComponent(acc)}` : '';
  try {
    const st = await fetchJSON(`/api/agent-hub/status${qs}`);
    if (!destroyed) renderHubStatus(st);
  } catch (_) {
    /* 轮询静默容错 */
  }
}

async function requestQrLogin() {
  const btn = el('hub-qr-btn');
  const refBtn = el('hub-qr-refresh-btn');
  if (btn) btn.disabled = true;
  if (refBtn) refBtn.disabled = true;
  try {
    const res = await fetchJSON('/api/agent-hub/qr', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ account: currentAccount() }),
    });
    if (destroyed) return;
    if (!res.ok || !res.qr_svg) throw new Error(res.error || '未能生成二维码');

    hubQrToken = res.qrcode || '';
    hubQrActive = true;

    const qrBox = el('hub-qr-box');
    if (qrBox) {
      // 后端纯本地生成的标准 SVG 几何路径
      const svgStr = String(res.qr_svg || '').trim();
      if (svgStr.startsWith('<svg')) {
        qrBox.innerHTML = svgStr;
      } else {
        qrBox.textContent = '二维码格式异常';
      }
    }
    const stLine = el('hub-qr-status');
    if (stLine) {
      stLine.classList.remove('warn');
      stLine.textContent = '请使用手机微信「扫一扫」扫描上方二维码';
    }
    if (hubStatus) renderHubStatus(hubStatus);
    startQrPoll();
    fetchHubLogs();
  } catch (e) {
    toast('获取登录二维码失败：' + (e.message || e), true);
  } finally {
    if (!destroyed) {
      if (btn) btn.disabled = false;
      if (refBtn) refBtn.disabled = false;
    }
  }
}

function startQrPoll() {
  stopQrPoll();
  const tick = async () => {
    if (destroyed || !hubQrActive || !hubQrToken) {
      stopQrPoll();
      return;
    }
    try {
      const qs = new URLSearchParams({ qrcode: hubQrToken });
      const acc = currentAccount();
      if (acc) qs.set('account', acc);
      const res = await fetchJSON(`/api/agent-hub/qr/poll?${qs.toString()}`);
      if (destroyed) return;
      const st = String(res.status || 'wait');
      const stLine = el('hub-qr-status');

      if (st === 'confirmed') {
        stopQrPoll();
        hubQrActive = false;
        hubQrToken = '';
        toast('微信机器人扫码登录成功！现在可以直接在手机微信提问');
        await refreshHubAll();
      } else if (st === 'scaned') {
        if (stLine) {
          stLine.classList.remove('warn');
          stLine.textContent = '已扫码！请在手机微信端点击「确认登录」';
        }
      } else if (st === 'expired') {
        stopQrPoll();
        if (stLine) {
          stLine.classList.add('warn');
          stLine.textContent = '二维码已过期，请点击下方「刷新二维码」重新获取';
        }
        fetchHubLogs();
      }
    } catch (_) {
      /* 网络抖动下一次继续轮询 */
    }
  };
  qrPollTimer = setInterval(tick, 2000);
}

function cancelQrLogin() {
  stopQrPoll();
  hubQrActive = false;
  hubQrToken = '';
  fetch('/api/agent-hub/qr/cancel', { method: 'POST' }).catch(() => {});
  if (hubStatus) renderHubStatus(hubStatus);
}

async function disconnectHub() {
  if (!window.confirm('确认断开微信机器人连接并清除本机保存的登录凭证吗？')) return;
  const btn = el('hub-disconnect-btn');
  if (btn) btn.disabled = true;
  try {
    await fetchJSON('/api/agent-hub/disconnect', { method: 'POST' });
    if (destroyed) return;
    hubQrActive = false;
    hubQrToken = '';
    stopQrPoll();
    toast('已断开微信机器人连接');
    await refreshHubAll();
  } catch (e) {
    toast('断开失败：' + (e.message || e), true);
  } finally {
    if (!destroyed && btn) btn.disabled = false;
  }
}

async function submitTestAsk(questionText) {
  const q = String(questionText || '').trim();
  if (!q || hubAsking) return;
  hubAsking = true;
  const btn = el('hub-test-send-btn');
  const inp = el('hub-test-input');
  const oldBtnTxt = btn ? btn.textContent : '发送试问';
  if (btn) {
    btn.disabled = true;
    btn.textContent = '查询中…';
  }
  try {
    const res = await fetchJSON('/api/agent-hub/test-ask', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ question: q, account: currentAccount() }),
    });
    if (destroyed) return;
    if (!res.ok) throw new Error(res.error || '查询失败');
    if (inp) inp.value = '';
    await Promise.all([fetchHubConversations(), fetchHubLogs()]);
    el('hub-conv-section')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (e) {
    toast('测试提问失败：' + (e.message || e), true);
  } finally {
    hubAsking = false;
    if (!destroyed && btn) {
      btn.disabled = false;
      btn.textContent = oldBtnTxt;
    }
  }
}

function renderConversations(items) {
  const listEl = el('hub-conv-list');
  if (!listEl || destroyed) return;
  if (!Array.isArray(items) || !items.length) {
    listEl.innerHTML = '<div class="hub-empty">暂无对话记录，扫码后在微信发消息或直接在上方试问都会记录在此。</div>';
    return;
  }
  listEl.innerHTML = items.map(it => {
    const isWx = it.source === 'wechat';
    const srcTag = `<span class="hub-src-tag${isWx ? ' wx' : ''}">${isWx ? '微信机器人' : '本机试问'}</span>`;
    const tools = (it.tools_used || []).map(t => {
      const label = TOOL_LABELS[t] || t;
      return `<span class="hub-tool-tag" title="${esc(t)}">${esc(label)}</span>`;
    }).join('');
    const dur = it.duration_ms ? `${(it.duration_ms / 1000).toFixed(1)}s` : '';
    const imgHtml = it.image_url
      ? `<div class="hub-conv-img-wrap"><img class="hub-conv-thumb" src="${esc(it.image_url)}" data-preview-src="${esc(it.image_url)}" alt="群聊总结图片" loading="lazy"></div>`
      : '';
    return `
      <article class="hub-conv-item">
        <div class="hub-conv-head">
          <div class="hub-conv-tags">${srcTag}${tools}</div>
          <span>${esc(it.time || '')}${dur ? ` · ${esc(dur)}` : ''}</span>
        </div>
        <div class="hub-conv-q">问：${esc(it.question || '')}</div>
        <div class="hub-conv-a">${esc(it.answer || '')}</div>
        ${imgHtml}
      </article>`;
  }).join('');
}

async function fetchHubConversations() {
  if (destroyed) return;
  try {
    const d = await fetchJSON('/api/agent-hub/conversations?limit=30');
    if (!destroyed) renderConversations(d.items || []);
  } catch (_) { /* 静默容错 */ }
}

async function clearHubConversations() {
  try {
    await fetchJSON('/api/agent-hub/conversations', { method: 'DELETE' });
    if (destroyed) return;
    toast('已清空对话历史记录');
    await Promise.all([fetchHubConversations(), fetchHubLogs()]);
  } catch (e) {
    toast('清空失败：' + (e.message || e), true);
  }
}

function renderHubLogs(items) {
  const box = el('hub-log-console');
  if (!box || destroyed) return;
  hubLogsCache = Array.isArray(items) ? items : [];
  if (!hubLogsCache.length) {
    box.innerHTML = '<div class="hub-log-empty">暂无匹配来源的运行日志。</div>';
    return;
  }
  box.innerHTML = hubLogsCache.map(r => {
    const lvl = String(r.level || 'INFO').toUpperCase();
    const cls = lvl === 'ERROR' ? ' err' : (lvl === 'WARN' ? ' warn' : '');
    return `<div class="hub-log-row">` +
      `<span class="hub-log-time">${esc(r.time || '')}</span>` +
      `<span class="hub-log-src${cls}">${esc(r.source || '系统')}</span>` +
      `<span class="hub-log-msg${cls}">${esc(r.message || '')}</span>` +
      `</div>`;
  }).join('');
}

async function fetchHubLogs() {
  if (destroyed) return;
  const src = el('hub-log-source')?.value || 'all';
  try {
    const d = await fetchJSON(`/api/agent-hub/logs?source=${encodeURIComponent(src)}&limit=120`);
    if (!destroyed) renderHubLogs(d.items || []);
  } catch (_) { /* 静默容错 */ }
}

async function copyHubLogs() {
  const txt = hubLogsCache.map(r => `${r.time} [${r.source}] ${r.level}: ${r.message}`).join('\n');
  if (!txt) {
    toast('当前没有可复制的日志');
    return;
  }
  const ok = await copyText(txt);
  toast(ok ? `已复制 ${hubLogsCache.length} 条运行日志` : '复制失败', !ok);
}

async function clearHubLogs() {
  try {
    await fetchJSON('/api/agent-hub/logs', { method: 'DELETE' });
    if (destroyed) return;
    toast('已清空运行日志');
    await fetchHubLogs();
  } catch (e) {
    toast('清空日志失败：' + (e.message || e), true);
  }
}

async function refreshHubAll() {
  await Promise.allSettled([
    fetchHubStatus(),
    fetchHubConversations(),
    fetchHubLogs(),
  ]);
}

function openImagePreview(src) {
  const modal = el('hub-img-modal');
  const pic = el('hub-img-modal-pic');
  if (!modal || !pic || !src) return;
  pic.src = src;
  modal.classList.remove('hidden');
}

function closeImagePreview() {
  const modal = el('hub-img-modal');
  const pic = el('hub-img-modal-pic');
  if (modal) modal.classList.add('hidden');
  if (pic) pic.removeAttribute('src');
}

// ════════════════════════════════════════════════════════════════
// 模块 B：Reader Skill
// ════════════════════════════════════════════════════════════════

function currentTarget() {
  const list = (skillOverview && skillOverview.targets) || [];
  return list.find(t => t.id === selectedTargetId) || list[0] || null;
}

function pickInitialTarget(targets) {
  if (!Array.isArray(targets) || !targets.length) return 'claude';
  const inst = targets.find(t => t.installed);
  if (inst) return inst.id;
  const det = targets.find(t => t.detected);
  if (det) return det.id;
  return targets[0].id;
}

function renderSkillOverview(ov, keepSelection = false) {
  if (destroyed || !ov) return;
  skillOverview = ov;
  const targets = ov.targets || [];
  if (!keepSelection || !targets.some(t => t.id === selectedTargetId)) {
    selectedTargetId = pickInitialTarget(targets);
  }

  // 顶栏状态与版本
  const statusPill = el('sk-status-pill');
  if (statusPill) {
    statusPill.textContent = ov.any_installed ? 'Skill 已装' : '可一键接入';
    statusPill.classList.toggle('on', !!ov.any_installed);
  }
  const verPill = el('sk-ver-pill');
  if (verPill) verPill.textContent = `v${ov.version || ''}`;

  // 顶部通知横条
  const bar = el('sk-notice-bar');
  const ntxt = el('sk-notice-txt');
  const hostDisp = (ov.base_url || '').replace(/^https?:\/\//, '');
  if (bar) bar.classList.toggle('warn', !ov.db_ready);
  if (ntxt) {
    ntxt.textContent = ov.db_ready
      ? `服务已就绪 · 本地 HTTP API (${hostDisp}) · 已解锁 ${ov.account_count} 个账号 · 聊天数据不经此 API 自动上传`
      : `本地 API 已就绪 (${hostDisp}) · 尚未检测到已解密账号（请先完成解密后再供 Agent 读取）`;
  }

  // 步骤 1 状态行
  if (el('sk-api-line')) el('sk-api-line').textContent = `本地 API：运行中 · ${hostDisp}`;
  if (el('sk-db-line')) {
    el('sk-db-line').textContent = ov.db_ready
      ? `数据库：已连接（${ov.account_count} 个账号）· Reader Skill：可用`
      : '数据库：暂未解密 · 请先在聊天页或引导向导完成一次解密';
  }

  // 折叠原文
  if (el('sk-raw-url')) el('sk-raw-url').textContent = ov.raw_url || '';
  if (el('sk-md-pre')) el('sk-md-pre').textContent = ov.skill_markdown || '';

  renderTargets();
}

function renderTargets() {
  if (destroyed || !skillOverview) return;
  const targets = skillOverview.targets || [];
  const wrap = el('sk-targets');
  if (wrap) {
    wrap.innerHTML = targets.map(t => {
      const on = t.id === selectedTargetId ? ' on' : '';
      const dot = t.installed ? '<span class="ag-t-dot" title="已安装"></span>' : '';
      const badge = t.installed
        ? '<span class="ag-t-tag">已装</span>'
        : (t.detected ? '<span class="ag-t-tag">已检出</span>' : '');
      return `<button type="button" class="ag-target-btn${on}" data-target-id="${esc(t.id)}">` +
        `${dot}<span>${esc(t.short || t.name)}</span>${badge}</button>`;
    }).join('');
  }

  const cur = currentTarget();
  if (!cur) return;
  if (el('sk-target-hint')) el('sk-target-hint').textContent = cur.hint || '';

  const installBtn = el('sk-install-btn');
  const copyPromptBtn = el('sk-copy-prompt-btn');
  const uninstallBtn = el('sk-uninstall-btn');
  const pathLine = el('sk-install-path');

  if (cur.can_install) {
    if (installBtn) {
      installBtn.classList.remove('hidden');
      installBtn.textContent = cur.installed
        ? (cur.up_to_date ? `重新写入到 ${cur.short}` : `更新到 ${cur.short}`)
        : `一键安装到 ${cur.short}`;
    }
    if (copyPromptBtn) copyPromptBtn.textContent = `复制给 ${cur.short}`;
    if (uninstallBtn) uninstallBtn.classList.toggle('hidden', !cur.installed);
    if (pathLine) {
      pathLine.classList.remove('hidden');
      const stateStr = cur.installed
        ? `已安装（v${cur.installed_version || skillOverview.version}）`
        : (cur.detected ? '本机已检测到该 Agent，点击上方按钮即可一键写入' : '尚未检测到该目录，一键安装会自动创建');
      pathLine.textContent = `安装路径：${cur.skill_path}  ·  ${stateStr}`;
    }
  } else {
    if (installBtn) installBtn.classList.add('hidden');
    if (copyPromptBtn) copyPromptBtn.textContent = '复制通用安装指令';
    if (uninstallBtn) uninstallBtn.classList.add('hidden');
    if (pathLine) {
      pathLine.classList.remove('hidden');
      pathLine.textContent = `直链拉取地址：${skillOverview.raw_url}`;
    }
  }
}

async function doInstallCurrent() {
  const cur = currentTarget();
  if (!cur || !cur.can_install) return;
  const btn = el('sk-install-btn');
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/mcp/skill/install', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ target: cur.id }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || '安装失败');
    if (d.overview) renderSkillOverview(d.overview, true);
    toast(`已安装 Reader Skill 到 ${cur.name}`);
  } catch (e) {
    toast('安装失败：' + (e.message || e), true);
  } finally {
    if (!destroyed && btn) btn.disabled = false;
  }
}

async function doUninstallCurrent() {
  const cur = currentTarget();
  if (!cur || !cur.can_install) return;
  const btn = el('sk-uninstall-btn');
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/mcp/skill/uninstall', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ target: cur.id }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || '卸载失败');
    if (d.overview) renderSkillOverview(d.overview, true);
    toast(d.message || '已卸载 Reader Skill');
  } catch (e) {
    toast('卸载失败：' + (e.message || e), true);
  } finally {
    if (!destroyed && btn) btn.disabled = false;
  }
}

async function copyInstallPrompt() {
  const cur = currentTarget();
  const txt = (cur && cur.install_prompt) || '';
  if (!txt) return;
  const ok = await copyText(txt);
  toast(ok ? `已复制 ${cur.short} 安装指令，直接粘贴到对话框即可` : '复制失败，请手动复制', !ok);
}

async function copyTestPrompt() {
  const txt = (skillOverview && skillOverview.test_prompt) || '';
  if (!txt) return;
  const ok = await copyText(txt);
  toast(ok ? '已复制测试问题，粘贴给 Agent 即可验证连通性' : '复制失败，请手动复制', !ok);
}

// ════════════════════════════════════════════════════════════════
// 模块 C：MCP 服务器与页面初始化
// ════════════════════════════════════════════════════════════════

async function load() {
  // 并行拉取 Agent Hub、Reader Skill、MCP 配置
  const acc = currentAccount();
  const hubQs = acc ? `?account=${encodeURIComponent(acc)}` : '';
  const [hubRes, convRes, logRes, skRes, mcpRes] = await Promise.allSettled([
    fetchJSON(`/api/agent-hub/status${hubQs}`),
    fetchJSON('/api/agent-hub/conversations?limit=30'),
    fetchJSON('/api/agent-hub/logs?source=all&limit=120'),
    fetchJSON('/api/mcp/skill/info'),
    fetchJSON('/api/mcp/info'),
  ]);
  if (destroyed) return;

  if (hubRes.status === 'fulfilled') renderHubStatus(hubRes.value);
  if (convRes.status === 'fulfilled') renderConversations(convRes.value.items || []);
  if (logRes.status === 'fulfilled') renderHubLogs(logRes.value.items || []);

  // 如果全局账号已选且微信机器人已连接但账号不一致，自动同步到当前账号
  if (acc && hubStatus && hubStatus.connected && hubStatus.account && hubStatus.account !== acc) {
    fetchJSON('/api/agent-hub/account', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ account: acc }),
    }).then(() => fetchHubStatus()).catch(() => {});
  }

  if (skRes.status === 'fulfilled') {
    renderSkillOverview(skRes.value, false);
  } else {
    toast('加载 Reader Skill 信息失败：' + (skRes.reason?.message || skRes.reason), true);
  }

  if (mcpRes.status === 'fulfilled') {
    const info = mcpRes.value;
    const cmd = info.command;
    el('m-cmd').textContent = `"${cmd.command}" ${cmd.args.join(' ')}`;
    el('m-json').textContent = info.client_config;
    el('m-path').textContent = info.config_path;
    const totalTools = (info.tools || []).length;
    if (el('ag-mcp-tab-sub')) {
      el('ag-mcp-tab-sub').textContent = `stdio 协议 · 共 ${totalTools} 个工具 · 开关与实时日志`;
    }
    if (el('m-tools-hint')) {
      el('m-tools-hint').textContent = `共 ${totalTools} 个工具，禁用后客户端 tools/list 不再返回`;
    }
    el('m-tools').innerHTML = totalTools
      ? info.tools.map(t => `
      <label class="m-tool">
        <input type="checkbox" data-t="${esc(t.name)}" ${t.enabled ? 'checked' : ''}>
        <div><b>${esc(t.name)}</b><span>${esc(t.description)}</span></div>
      </label>`).join('')
      : '<div class="empty">暂无注册工具</div>';
  } else {
    el('m-tools').innerHTML = `<div class="empty">${esc(mcpRes.reason?.message || '加载失败')}</div>`;
  }

  // Tab 切换绑定
  el('ag-tab-hub')?.addEventListener('click', () => switchTab('hub'));
  el('ag-tab-skill')?.addEventListener('click', () => switchTab('skill'));
  el('ag-tab-mcp')?.addEventListener('click', () => switchTab('mcp'));

  // 微信机器人（Agent Hub）事件绑定
  el('hub-qr-btn')?.addEventListener('click', requestQrLogin);
  el('hub-qr-refresh-btn')?.addEventListener('click', requestQrLogin);
  el('hub-qr-cancel-btn')?.addEventListener('click', cancelQrLogin);
  el('hub-disconnect-btn')?.addEventListener('click', disconnectHub);
  el('hub-goto-test-btn')?.addEventListener('click', () => {
    const inp = el('hub-test-input');
    inp?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    inp?.focus();
  });

  document.querySelectorAll('[data-hub-q]').forEach(btn => {
    btn.addEventListener('click', () => {
      const q = btn.getAttribute('data-hub-q') || '';
      const inp = el('hub-test-input');
      if (inp) inp.value = q;
      submitTestAsk(q);
    });
  });

  el('hub-test-form')?.addEventListener('submit', (ev) => {
    ev.preventDefault();
    submitTestAsk(el('hub-test-input')?.value || '');
  });
  el('hub-conv-refresh-btn')?.addEventListener('click', () => {
    fetchHubConversations();
    fetchHubStatus();
  });
  el('hub-conv-clear-btn')?.addEventListener('click', clearHubConversations);
  el('hub-conv-list')?.addEventListener('click', (ev) => {
    const img = ev.target.closest('[data-preview-src]');
    if (img) openImagePreview(img.getAttribute('data-preview-src'));
  });
  el('hub-img-modal-close')?.addEventListener('click', closeImagePreview);
  el('hub-img-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('hub-img-modal')) closeImagePreview();
  });

  el('hub-log-source')?.addEventListener('change', fetchHubLogs);
  el('hub-log-copy-btn')?.addEventListener('click', copyHubLogs);
  el('hub-log-clear-btn')?.addEventListener('click', clearHubLogs);

  // Reader Skill 事件绑定
  el('sk-preview-btn')?.addEventListener('click', () => {
    switchTab('skill');
    const det = el('sk-details');
    if (det) {
      det.open = true;
      det.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  });
  el('sk-copy-top-btn')?.addEventListener('click', copyInstallPrompt);
  el('sk-copy-prompt-btn')?.addEventListener('click', copyInstallPrompt);
  el('sk-copy-test-btn')?.addEventListener('click', copyTestPrompt);
  el('sk-install-btn')?.addEventListener('click', doInstallCurrent);
  el('sk-uninstall-btn')?.addEventListener('click', doUninstallCurrent);
  el('sk-copy-md-btn')?.addEventListener('click', async () => {
    const md = (skillOverview && skillOverview.skill_markdown) || '';
    if (!md) return;
    const ok = await copyText(md);
    toast(ok ? '已复制完整 SKILL.md' : '复制失败', !ok);
  });
  el('sk-targets')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-target-id]');
    if (!btn) return;
    selectedTargetId = btn.dataset.targetId || 'claude';
    renderTargets();
  });

  // MCP 事件绑定
  el('m-save')?.addEventListener('click', save);
  el('m-all')?.addEventListener('click', () => setAllTools(true));
  el('m-none')?.addEventListener('click', () => setAllTools(false));
  document.querySelectorAll('.copy-btn').forEach(b => {
    b.addEventListener('click', () => copy(b.dataset.target, b));
  });

  // 启动后台轻量轮询（仅当前激活 Tab 工作）
  pollLogs();
  startHubPolling();
}

function startHubPolling() {
  if (hubPollTimer) clearInterval(hubPollTimer);
  hubPollTimer = setInterval(() => {
    if (destroyed || document.hidden || activeTab !== 'hub') return;
    fetchHubStatus();
    fetchHubLogs();
    if (hubStatus && hubStatus.connected) {
      fetchHubConversations();
    }
  }, 3000);
}

function setAllTools(on) {
  el('m-tools').querySelectorAll('input[type=checkbox]').forEach(cb => {
    cb.checked = on;
  });
}

async function save() {
  const tools = {};
  el('m-tools').querySelectorAll('input[type=checkbox]').forEach(cb => {
    tools[cb.dataset.t] = cb.checked;
  });
  const btn = el('m-save');
  btn.disabled = true;
  try {
    await fetchJSON('/api/mcp/config', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ tools }),
    });
    const msg = el('m-save-msg');
    if (msg) {
      msg.textContent = '已保存';
      setTimeout(() => { if (msg.isConnected) msg.textContent = ''; }, 3000);
    }
    toast('MCP 工具配置已保存');
  } catch (e) {
    toast('保存失败：' + e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function copy(target, btn) {
  const text = el(target)?.textContent ?? '';
  const ok = await copyText(text);
  if (!btn.isConnected) return;
  if (ok) {
    btn.textContent = '已复制';
    setTimeout(() => { if (btn.isConnected) btn.textContent = '复制'; }, 1500);
  } else {
    toast('复制失败，请手动选择', true);
  }
}

// ── MCP 调用日志 ───────────────────────────────────────────────

async function pollLogs() {
  if (pollTimer) clearInterval(pollTimer);
  const box = el('m-log');
  const render = (lines) => {
    const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.innerHTML = lines.map(ln => {
      let cls = 'log-line';
      if (ln.includes('[ERROR]')) cls += ' err';
      else if (ln.includes('完成')) cls += ' ok';
      return `<div class="${cls}">${esc(ln)}</div>`;
    }).join('') || '<div class="log-line dim">暂无日志…</div>';
    if (stick) box.scrollTop = box.scrollHeight;
  };
  const fetchLogs = async () => {
    if (destroyed || document.hidden) return;
    if (activeTab !== 'mcp') return;
    try {
      const d = await fetchJSON('/api/mcp/logs?limit=200');
      if (destroyed) return;
      render(d.logs || []);
      el('m-log-meta').textContent = `日志文件: ${d.path || ''} · 共 ${d.total || 0} 行（最近）`;
    } catch (e) {
      if (destroyed) return;
      box.innerHTML = `<div class="log-line">获取日志失败: ${esc(e.message)}</div>`;
    }
  };
  fetchMcpLogsNow = fetchLogs;
  await fetchLogs();
  if (destroyed) return;
  pollTimer = setInterval(fetchLogs, 2000);
}

export async function init() {
  destroyed = false;
  activeTab = 'hub';
  hubQrActive = false;
  hubQrToken = '';
  hubAsking = false;
  await load();
}

export function destroy() {
  destroyed = true;
  fetchMcpLogsNow = null;
  stopQrPoll();
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  if (hubPollTimer) { clearInterval(hubPollTimer); hubPollTimer = null; }
}
