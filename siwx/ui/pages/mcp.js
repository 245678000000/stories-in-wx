/* Agent 接入页 —— Reader Skill 快速接入 + MCP stdio 服务器配置与日志 */
const { esc, fetchJSON, copyText, toast } = window.SX;

function el(id) { return document.getElementById(id); }

let pollTimer = null;
let destroyed = false;   // 存活哨兵：切页后拦截未完成的异步回调
let activeTab = 'skill';
let skillOverview = null;
let selectedTargetId = 'claude';

let fetchMcpLogsNow = null;

function switchTab(tab) {
  activeTab = tab === 'mcp' ? 'mcp' : 'skill';
  el('ag-tab-skill')?.classList.toggle('on', activeTab === 'skill');
  el('ag-tab-mcp')?.classList.toggle('on', activeTab === 'mcp');
  el('ag-tab-skill')?.setAttribute('aria-selected', activeTab === 'skill' ? 'true' : 'false');
  el('ag-tab-mcp')?.setAttribute('aria-selected', activeTab === 'mcp' ? 'true' : 'false');
  el('ag-pane-skill')?.classList.toggle('hidden', activeTab !== 'skill');
  el('ag-pane-mcp')?.classList.toggle('hidden', activeTab !== 'mcp');
  if (activeTab === 'mcp' && typeof fetchMcpLogsNow === 'function') {
    fetchMcpLogsNow();
  }
}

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
    statusPill.textContent = ov.any_installed ? '已安装' : '可一键安装';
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

async function load() {
  // 并行拉取 Reader Skill 概览与 MCP 配置信息
  const [skRes, mcpRes] = await Promise.allSettled([
    fetchJSON('/api/mcp/skill/info'),
    fetchJSON('/api/mcp/info'),
  ]);
  if (destroyed) return;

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

  // 事件绑定
  el('ag-tab-skill')?.addEventListener('click', () => switchTab('skill'));
  el('ag-tab-mcp')?.addEventListener('click', () => switchTab('mcp'));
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

  el('m-save')?.addEventListener('click', save);
  el('m-all')?.addEventListener('click', () => setAllTools(true));
  el('m-none')?.addEventListener('click', () => setAllTools(false));
  document.querySelectorAll('.copy-btn').forEach(b => {
    b.addEventListener('click', () => copy(b.dataset.target, b));
  });

  // 启动 MCP 调用日志轮询
  pollLogs();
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

export async function init() { destroyed = false; activeTab = 'skill'; await load(); }
export function destroy() {
  destroyed = true;
  fetchMcpLogsNow = null;
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}
