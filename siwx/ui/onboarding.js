/* 首启全屏引导向导（壳层组件，由 app.js 调起）
 *
 * 两种模式：
 *   first —— 4 屏：同意条款 → 选号 → 提取并解密 → 「接下来做什么」总览；
 *            未完成配置前不可关闭，
 *            壳层导航由 app.js 的 overlayOpen 守卫冻结。提取无法成功时提供
 *            「暂时跳过，稍后配置」出口：只写独立的 siwx-setup-skipped 标记
 *            （绝不写 siwx-setup-done），由 app.js 据此放行进主界面排障，
 *            侧栏常驻「引导未完成」入口可随时续跑。
 *   add   —— 2 步：选号 → 提取并解密；可随时关闭（右上角 × / Esc），
 *            已配置用户从账号下拉「＋ 添加账号」或各页空态入口进入；
 *            completable 时（跳过后的续跑）完成提取即计为完成配置。
 *
 * 逻辑迁移自原 guide 页（状态检测 / 账号选择 / 手动路径 / 一键提取解密），
 * 样式（.ob-* 与共用账号卡）在 app.css，壳层组件不加载独立 CSS。
 */
const { esc, fetchJSON, startJob, renderLog, setSetupDone } = window.SX;

/** 绑定密钥文件拖拽 / 点击读取到文本框（支持 json/txt/key/bin，全平台通用） */
function bindKeyDropzone(zone, fileInput, textarea, msgEl) {
  if (!zone || !fileInput || !textarea) return;
  const loadFile = (file) => {
    if (!file) return;
    if (file.size > 4 * 1024 * 1024) {
      if (msgEl) { msgEl.textContent = '密钥文件过大（超过 4MB），请选择文本或 JSON 密钥文件'; msgEl.className = 'g-manual-msg err'; }
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      textarea.value = String(reader.result || '').trim();
      if (msgEl) {
        msgEl.textContent = `已载入文件「${file.name}」，点击下方按钮即可校验并保存。`;
        msgEl.className = 'g-manual-msg ok';
      }
      textarea.focus();
    };
    reader.onerror = () => {
      if (msgEl) { msgEl.textContent = '读取文件失败，请重试或直接复制粘贴内容'; msgEl.className = 'g-manual-msg err'; }
    };
    reader.readAsText(file, 'utf-8');
  };
  zone.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    if (fileInput.files && fileInput.files[0]) loadFile(fileInput.files[0]);
    fileInput.value = '';
  });
  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('over'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('over'));
  zone.addEventListener('drop', (e) => {
    e.preventDefault();
    zone.classList.remove('over');
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) loadFile(f);
  });
}

/** 唤起原生系统文件夹选择器，填入目标输入框 */
async function pickSystemFolder(promptText, targetInput, msgEl, onPicked) {
  if (msgEl) { msgEl.textContent = '正在打开系统文件夹选择窗口…'; msgEl.className = 'g-manual-msg'; }
  try {
    const r = await fetch('/api/system/pick-folder', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ prompt: promptText }),
    });
    const d = await r.json();
    if (d.ok && d.path) {
      if (targetInput) targetInput.value = d.path;
      if (msgEl) { msgEl.textContent = ''; msgEl.className = 'g-manual-msg'; }
      if (onPicked) onPicked(d.path);
    } else if (d.cancelled) {
      if (msgEl) { msgEl.textContent = ''; msgEl.className = 'g-manual-msg'; }
    } else if (msgEl) {
      msgEl.textContent = d.error || '请直接粘贴文件夹路径';
      msgEl.className = 'g-manual-msg err';
    }
  } catch (e) {
    if (msgEl) { msgEl.textContent = `打开选择窗口失败：${e.message}`; msgEl.className = 'g-manual-msg err'; }
  }
}

let ov = null;              // 遮罩根元素（存在即向导打开中）
let card = null;
let body = null;
let onCloseCb = null;
let disclaimerVersion = '';
let closable = false;
let state = null;
let escHandler = null;

function chipBar() {
  const labels = state.mode === 'first'
    ? ['同意条款', '选号', '提取并解密', '接下来做什么']
    : ['选号', '提取并解密'];
  const cur = state.screen === 'disclaimer' ? 1
            : state.screen === 'accounts' ? (state.mode === 'first' ? 2 : 1)
            : state.screen === 'next' ? 4
            : (state.mode === 'first' ? 3 : 2);
  return labels.map((l, i) =>
    `<span class="g-chip${i + 1 === cur ? ' on' : (i + 1 < cur ? ' done' : '')}">${i + 1} ${esc(l)}</span>`).join('');
}

function renderHead() {
  card.querySelector('.ob-steps').innerHTML = chipBar();
  card.querySelector('.ob-close').hidden = !closable;
}

/* ── 屏 1（仅 first 模式）：欢迎 + 免责声明 ───────────────────── */
function showDisclaimer() {
  state.screen = 'disclaimer';
  renderHead();
  body.innerHTML = `
    <h2 class="g-title">欢迎使用 stories-in-wx</h2>
    <p class="dim g-desc">三步完成配置：同意条款 → 选择微信号 → 一键提取密钥并解密，然后进入主界面。<br>
       全程只读扫描微信进程，无需管理员；密钥保存在本机（Windows 加密存储，其他平台为明文文件，详见声明第六条），结果全部缓存，只跑一次。</p>
    <div class="ob-disc disc-body">加载声明…</div>
    <div class="ob-actions">
      <button class="btn" id="ob-decline">不同意并退出</button>
      <button class="btn btn-primary" id="ob-agree" disabled>请先阅读声明…</button>
    </div>`;
  const agree = body.querySelector('#ob-agree');
  const disc = body.querySelector('.ob-disc');
  loadDisclaimerText(disc, agree);
  body.querySelector('#ob-decline').addEventListener('click', () => {
    window.close();                          // 仅对脚本打开的窗口有效
    body.querySelector('.ob-actions').remove();
    body.insertAdjacentHTML('beforeend',
      '<div class="card"><h2>你未同意免责声明</h2>' +
      '<p class="dim">已停止提供服务，请关闭本页并删除本工具。若为误点，可返回重新阅读。</p></div>');
    const back = document.createElement('button');
    back.className = 'btn';
    back.textContent = '← 返回重新阅读声明';
    back.style.marginTop = '10px';
    back.addEventListener('click', showDisclaimer);
    body.querySelector('.card').appendChild(back);
  });
  agree.addEventListener('click', () => {
    if (disclaimerVersion) localStorage.setItem('siwx-disclaimer-ack', disclaimerVersion);
    localStorage.setItem('siwx-disclaimer-ack-ts', String(Date.now()));   // 前端留痕：确认时间戳
    showAccounts();
  });
}

/* 声明全文加载（初始 + 失败重试共用）。加载失败必须保持「同意」禁用：
   条款一行未展示就允许确认属 fail-open，确认动作与「已阅读」完全脱钩。 */
function loadDisclaimerText(disc, agree) {
  fetch(`/pages/disclaimer.html?v=${Date.now()}`)
    .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.text(); })
    .then(html => {
      if (!body.contains(disc)) return;      // 向导已切屏/关闭
      disc.innerHTML = html;
      agree.disabled = false;
      agree.textContent = '我已阅读并同意 →';
    })
    .catch(e => {
      if (!body.contains(disc)) return;
      disc.innerHTML = `<div class="empty">免责声明加载失败：${esc(e.message)}<br>请检查后端服务后重试。</div>`;
      const retry = document.createElement('button');
      retry.className = 'btn btn-sm';
      retry.textContent = '重新加载声明';
      retry.style.marginTop = '8px';
      retry.addEventListener('click', () => {
        disc.innerHTML = '加载声明…';
        loadDisclaimerText(disc, agree);
      });
      disc.appendChild(retry);
    });
}

/* ── 账号列表（向导 / 设置页共用的徽标逻辑）──────────────────── */
function badge(cached, total) {
  if (!total) return '<span class="badge badge-none">无数据</span>';
  if (cached >= total) return `<span class="badge badge-full">缓存 ✓ ${cached}/${total}</span>`;
  if (cached > 0) return `<span class="badge badge-part">缓存 ${cached}/${total}</span>`;
  return '<span class="badge badge-none">未提取</span>';
}

/* ── 屏 2：选号 ──────────────────────────────────────────────── */
function showAccounts() {
  state.screen = 'accounts';
  state.account = null;
  renderHead();
  body.innerHTML = `
    <h2 class="g-title">选择微信号</h2>
    <p class="dim g-desc">已列出本机全部数据目录；带「缓存 ✓」的账号之前配置过，重跑也是秒回。</p>
    <div id="ob-check" class="g-check">正在检测环境…</div>
    <div id="ob-accounts" class="accounts"><div class="empty">检测中…</div></div>
    <div class="ob-manual-entry">
      <div class="ob-alt-bar">
        <button class="btn btn-sm" id="ob-manual-toggle">＋ 手动指定数据目录</button>
        <button class="btn btn-sm" id="ob-imp-toggle">📂 直接导入已解密数据库（免密钥）</button>
      </div>
      <div class="g-manual" id="ob-manual-box" hidden>
        <div class="g-manual-title">直接指定微信数据目录</div>
        <p class="dim g-manual-hint">可填写 xwechat_files 根目录、账号目录、db_storage、其内部子目录或具体 .db 文件；根目录下有多个账号也会一起识别。<br>
           微信内获取路径：微信设置 → 文件管理 → 打开文件夹 → 复制地址栏路径。</p>
        <div class="g-manual-row">
          <input id="ob-manual-path" class="g-input" type="text" placeholder="例如: D:\\xwechat_files\\wxid_xxx\\db_storage">
          <button class="btn" id="ob-manual-pick" type="button">选择文件夹</button>
          <button class="btn btn-primary" id="ob-manual-add">验证并保存</button>
        </div>
        <div id="ob-manual-msg" class="g-manual-msg"></div>
      </div>
      <div class="g-manual" id="ob-imp-box" hidden>
        <div class="g-manual-title">直接导入已解密的明文数据库（零破解 · 无需打开微信）</div>
        <p class="dim g-manual-hint">如果你已在其他工具或 Windows 电脑上解密好了微信数据库（包含明文 <code>message_*.db</code> / <code>contact.db</code> / <code>sns.db</code> 等），直接选择该文件夹即可自动归类导入，只读复制绝不修改原目录。</p>
        <div class="g-manual-row">
          <input id="ob-imp-path" class="g-input" type="text" placeholder="选择或粘贴包含已解密 .db 文件的文件夹路径">
          <button class="btn" id="ob-imp-pick" type="button">选择文件夹</button>
          <button class="btn btn-primary" id="ob-imp-scan" type="button">扫描检测</button>
        </div>
        <div id="ob-imp-preview" class="g-imp-preview" hidden></div>
        <div id="ob-imp-msg" class="g-manual-msg"></div>
      </div>
    </div>
    <div class="ob-actions">
      ${state.mode === 'first' ? '<button class="btn" id="ob-back">← 上一步</button>' : ''}
      <button class="btn btn-primary" id="ob-next" disabled>下一步 →</button>
    </div>`;
  body.querySelector('#ob-back')?.addEventListener('click', showDisclaimer);
  body.querySelector('#ob-next').addEventListener('click', () => {
    if (state.account) showExtract();
  });
  body.querySelector('#ob-manual-toggle').addEventListener('click', () => {
    const b = body.querySelector('#ob-manual-box');
    b.hidden = !b.hidden;
    if (!b.hidden) body.querySelector('#ob-imp-box').hidden = true;
  });
  body.querySelector('#ob-imp-toggle').addEventListener('click', () => {
    const b = body.querySelector('#ob-imp-box');
    b.hidden = !b.hidden;
    if (!b.hidden) body.querySelector('#ob-manual-box').hidden = true;
  });
  body.querySelector('#ob-manual-pick')?.addEventListener('click', () =>
    pickSystemFolder('请选择微信数据目录（xwechat_files 或 db_storage）',
      body.querySelector('#ob-manual-path'), body.querySelector('#ob-manual-msg'))
  );
  body.querySelector('#ob-manual-add').addEventListener('click', addManualPath);
  body.querySelector('#ob-imp-pick')?.addEventListener('click', () =>
    pickSystemFolder('请选择包含已解密微信 .db 数据库的文件夹',
      body.querySelector('#ob-imp-path'), body.querySelector('#ob-imp-msg'), () => inspectDecryptedInWizard())
  );
  body.querySelector('#ob-imp-scan')?.addEventListener('click', inspectDecryptedInWizard);
  checkEnv();
}

async function inspectDecryptedInWizard() {
  const pathInput = body.querySelector('#ob-imp-path');
  const prevBox = body.querySelector('#ob-imp-preview');
  const msg = body.querySelector('#ob-imp-msg');
  const scanBtn = body.querySelector('#ob-imp-scan');
  const srcPath = (pathInput?.value || '').trim();
  if (!srcPath) {
    msg.textContent = '请先选择或输入已解密数据库所在文件夹';
    msg.className = 'g-manual-msg err';
    return;
  }
  scanBtn.disabled = true;
  scanBtn.textContent = '扫描中…';
  prevBox.hidden = true;
  msg.textContent = '';
  try {
    const r = await fetch('/api/import/decrypted/inspect', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ path: srcPath }),
    });
    const d = await r.json();
    if (!body || !prevBox || !body.contains(prevBox)) return;
    if (!d.ok) {
      msg.textContent = d.error || '扫描失败';
      msg.className = 'g-manual-msg err';
      return;
    }
    const cats = d.categories || {};
    const chips = [
      cats.message ? `聊天分片 ${cats.message} 个` : '',
      cats.contact ? `联系人 ${cats.contact} 个` : '',
      cats.session ? `会话 ${cats.session} 个` : '',
      cats.sns ? `朋友圈 ${cats.sns} 个` : '',
      cats.favorite ? `收藏 ${cats.favorite} 个` : '',
      cats.media ? `媒体索引 ${cats.media} 个` : '',
      cats.head_image ? `头像库 ${cats.head_image} 个` : '',
    ].filter(Boolean);
    prevBox.innerHTML = `
      <div><b>检测到 ${d.plain_count} 个已解密明文库</b>（共 ${d.total_mb} MB${d.encrypted_count ? `，已自动跳过 ${d.encrypted_count} 个未解密加密库` : ''}）</div>
      <div class="g-imp-chips">${chips.map(c => `<span class="g-imp-chip">${esc(c)}</span>`).join('') || '<span class="g-imp-chip">标准 SQLite 库</span>'}</div>
      <div class="g-manual-row">
        <input id="ob-imp-acc" class="g-input" type="text" value="${esc(d.suggested_account || '')}" placeholder="导入后的账号标识名">
        <button class="btn btn-primary" id="ob-imp-do" type="button">一键导入并进入主界面</button>
      </div>`;
    prevBox.hidden = false;
    prevBox.querySelector('#ob-imp-do').addEventListener('click', async () => {
      const doBtn = prevBox.querySelector('#ob-imp-do');
      const accName = (prevBox.querySelector('#ob-imp-acc')?.value || '').trim();
      doBtn.disabled = true;
      doBtn.textContent = '正在复制导入…';
      msg.textContent = '正在按标准结构只读复制数据库，请稍候…';
      msg.className = 'g-manual-msg';
      try {
        const r2 = await fetch('/api/import/decrypted', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ path: d.source_dir, account: accName, overwrite: true }),
        });
        const d2 = await r2.json();
        if (!body || !msg || !body.contains(msg)) return;
        if (d2.ok) {
          msg.textContent = d2.message || '导入成功！';
          msg.className = 'g-manual-msg ok';
          state.account = { wxid: d2.account };
          if (state.mode === 'first') showNextSteps();
          else finish();
        } else {
          msg.textContent = d2.error || '导入失败';
          msg.className = 'g-manual-msg err';
          doBtn.disabled = false;
          doBtn.textContent = '一键导入并进入主界面';
        }
      } catch (e2) {
        msg.textContent = `导入异常：${e2.message}`;
        msg.className = 'g-manual-msg err';
        doBtn.disabled = false;
        doBtn.textContent = '一键导入并进入主界面';
      }
    });
  } catch (e) {
    msg.textContent = `扫描失败：${e.message}`;
    msg.className = 'g-manual-msg err';
  } finally {
    if (scanBtn?.isConnected) { scanBtn.disabled = false; scanBtn.textContent = '扫描检测'; }
  }
}

async function checkEnv() {
  const box = body.querySelector('#ob-check');
  if (!box) return;
  box.textContent = '正在检测环境…';
  try {
    const s = await fetchJSON('/api/status');
    if (!body.contains(box)) return;
    state.accounts = s.accounts || [];
    state.wechatRunning = s.wechat_running;
    const wx = s.wechat_running
      ? `<div><span class="dot ok"></span>微信运行中（${s.pids.length} 进程）</div>`
      : `<div><span class="dot warn"></span>微信未运行 —— 提取密钥需要微信在线，请先启动并登录</div>`;
    const accs = state.accounts.length
      ? `<div><span class="dot ok"></span>发现 ${state.accounts.length} 个微信号数据目录</div>`
      : `<div><span class="dot warn"></span>未自动找到微信数据目录 —— 可在下方手动指定路径</div>`;
    const ks = s.stored_salts
      ? `<div><span class="dot ok"></span>密钥库已有 ${s.stored_salts} 条缓存</div>`
      : `<div><span class="dot dim"></span>密钥库为空（首次运行）</div>`;
    box.innerHTML = wx + accs + ks;
    renderAccountList();
  } catch (e) {
    if (!body.contains(box)) return;
    box.innerHTML = `<div><span class="dot err"></span>后端离线：${esc(e.message)}</div>`;
    const retry = document.createElement('button');
    retry.className = 'btn btn-sm';
    retry.textContent = '重新检测';
    retry.style.marginTop = '8px';
    retry.addEventListener('click', checkEnv);
    box.appendChild(retry);
  }
}

function renderAccountList() {
  const el0 = body.querySelector('#ob-accounts');
  if (!el0) return;
  const seen = new Set();
  const all = [...(state.accounts || []), ...(state.manualAccounts || [])].filter(a => {
    const key = String(a.db_dir || '').toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  if (!all.length) {
    el0.innerHTML = '<div class="empty">未找到账号 — 可用下方「手动指定数据目录」添加</div>';
    // 环境无法满足（无数据目录）时同样不给失败出口留死角
    if (state.mode === 'first') addSkipExit(el0);
    return;
  }
  el0.innerHTML = all.map((a, i) => {
    const isManual = !!a.manual;
    const isSel = state.account && state.account.db_dir === a.db_dir;
    return `
    <div class="acc ${isSel ? 'sel' : ''}" data-i="${i}">
      <div class="avatar">${esc((a.wxid || '').replace(/^wxid_/, '').slice(0, 2).toUpperCase())}</div>
      <div class="acc-main"><b>${esc(a.wxid)}</b><span>${a.db_count || '?'} 个数据库${isManual ? ' · 手动' : ''}</span></div>
      ${isManual ? '<span class="pill pill-gray">手动</span>' : badge(a.keys_cached, a.total_salts)}
    </div>`;
  }).join('');
  el0.querySelectorAll('.acc').forEach(node => {
    node.addEventListener('click', () => {
      state.account = all[Number(node.dataset.i)];
      el0.querySelectorAll('.acc').forEach(c => c.classList.remove('sel'));
      node.classList.add('sel');
      body.querySelector('#ob-next').disabled = false;
    });
  });
  // 只有一个账号时自动选中，省一次点击
  if (!state.account && all.length === 1) {
    state.account = all[0];
    el0.querySelector('.acc')?.classList.add('sel');
    body.querySelector('#ob-next').disabled = false;
  }
}

async function addManualPath() {
  const input = body.querySelector('#ob-manual-path');
  const msg = body.querySelector('#ob-manual-msg');
  const add = body.querySelector('#ob-manual-add');
  const path = input.value.trim();
  if (!path) {
    msg.textContent = '请输入路径';
    msg.className = 'g-manual-msg err';
    return;
  }
  add.disabled = true;
  const oldText = add.textContent;
  add.textContent = '验证中…';
  msg.textContent = '';
  try {
    const r = await fetch('/api/discover/validate', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    const d = await r.json();
    if (d.ok) {
      if (!state.manualAccounts) state.manualAccounts = [];
      const items = (d.accounts?.length ? d.accounts : [{ wxid: d.wxid, db_dir: d.db_dir, db_count: d.db_count }])
        .map(a => ({ wxid: a.wxid, db_dir: a.db_dir, db_count: a.db_count || 0,
                     keys_cached: 0, total_salts: 0, manual: true }));
      for (const acc of items) {
        const exists = [...(state.accounts || []), ...state.manualAccounts]
          .some(a => String(a.db_dir || '').toLowerCase() === String(acc.db_dir || '').toLowerCase());
        if (!exists) state.manualAccounts.push(acc);
      }
      state.account = items[0];
      msg.textContent = `已保存 ${items.length} 个账号：${items.map(a => a.wxid).join('、')}`;
      msg.className = 'g-manual-msg ok';
      input.value = '';
      renderAccountList();
    } else {
      msg.textContent = d.error;
      msg.className = 'g-manual-msg err';
    }
  } catch (e) {
    msg.textContent = `验证失败: ${e.message}`;
    msg.className = 'g-manual-msg err';
  } finally {
    add.disabled = false;
    add.textContent = oldText;
  }
}

/* ── 屏 3：提取并解密 ────────────────────────────────────────── */
function showExtract() {
  state.screen = 'extract';
  state.offlineConfirmed = false;
  renderHead();
  const isMac = navigator.platform === 'MacIntel' || navigator.platform.includes('Mac');
  body.innerHTML = `
    <h2 class="g-title">提取密钥并解密</h2>
    ${isMac ? `
      <div class="g-nosip-card" id="ob-nosip-card">
        <div class="g-nosip-head">
          <div class="g-nosip-title">✨ macOS 免关 SIP 一键取密助手 <span class="g-nosip-badge">推荐</span></div>
          <button class="btn btn-sm hidden" id="ob-nosip-clean" type="button">清理残留副本</button>
        </div>
        <div class="g-nosip-steps">
          <div class="g-nosip-step"><b>① 安全复制临时副本</b>仅克隆临时微信，绝不改动原版 /Applications/WeChat.app，无需关闭 SIP。</div>
          <div class="g-nosip-step"><b>② 手机扫码登录一次</b>弹出临时微信窗口后扫码登录，软件自动捕获 32 位密钥并验真入库。</div>
          <div class="g-nosip-step"><b>③ 自动销毁并解密</b>取密完成后立即删除临时副本，之后照常使用官方微信与实时同步。</div>
        </div>
        <div class="g-nosip-env" id="ob-nosip-env">正在检测 macOS 微信与调试环境…</div>
        <div class="ob-actions" style="margin-top:0">
          <button class="btn btn-primary" id="ob-nosip-run" disabled>✨ 免关 SIP 一键取密并解密</button>
          <button class="btn hidden" id="ob-nosip-cancel" type="button">取消取密</button>
        </div>
        <div class="g-nosip-banner hidden" id="ob-nosip-banner"></div>
      </div>` : ''}
    <p class="dim g-desc" id="ob-extract-hint"></p>
    <div id="ob-wxwarn" class="ob-warn" hidden>
      <b>未检测到微信进程。</b>提取密钥需要微信正在运行并已登录；也可离线提取（仅使用已缓存的密钥）。
      <div class="ob-warn-row">
        <button class="btn btn-sm" id="ob-wx-recheck">我已启动微信，重新检测</button>
        <button class="btn btn-sm" id="ob-wx-skip">仍然继续（离线提取）</button>
      </div>
    </div>
    <div class="ob-actions">
      <button class="btn" id="ob-back2">← 上一步</button>
      <button class="btn ${isMac ? '' : 'btn-primary'}" id="ob-run">${isMac ? '标准模式提取（需已关 SIP）' : '提取并解密'}</button>
      <button class="btn" id="ob-key-toggle">＋ 导入已有密钥</button>
      <button class="btn btn-primary hidden" id="ob-finish">完成并进入主界面</button>
    </div>
    <div class="g-manual" id="ob-key-box" hidden>
      <div class="g-manual-title">导入已有密钥（支持拖拽密钥文件或直接粘贴，无需打开微信）</div>
      <p class="dim g-manual-hint">支持 64 位十六进制主密钥（自动按各库 salt 派生）、单库原始密钥、<code>x'...'</code>、<code>all_keys.json</code> / <code>key_info.json</code> / <code>keystore.bin</code> 等常见格式。仅通过本地 HMAC 验真的密钥会被保存。</p>
      <div class="g-dropzone" id="ob-key-drop">
        <span>📎 拖拽密钥文件到这里，或点击选择（.json / .txt / .key / .bin）</span>
        <span class="btn btn-sm" style="pointer-events:none">选择文件</span>
        <input type="file" id="ob-key-file" accept=".json,.txt,.key,.bin,text/plain,application/json" hidden>
      </div>
      <textarea id="ob-key-input" class="g-textarea" spellcheck="false" autocomplete="off"
        placeholder="粘贴 64 位十六进制密钥，或包含密钥的 JSON / 多行文本…"></textarea>
      <div class="g-manual-actions">
        <button class="btn btn-primary" id="ob-key-save-dec">保存密钥并立即解密</button>
        <button class="btn" id="ob-key-save">仅验证并保存</button>
      </div>
      <div id="ob-key-msg" class="g-manual-msg"></div>
    </div>
    <div id="ob-progress" class="progress hidden"><div class="bar"></div></div>
    <div id="ob-log" class="console hidden"></div>
    <div id="ob-result" class="g3-res"></div>`;
  const hint = body.querySelector('#ob-extract-hint');
  hint.textContent = state.account
    ? `目标账号：${state.account.wxid}${state.account.keys_cached ? `（已有 ${state.account.keys_cached}/${state.account.total_salts} 条缓存密钥，直接解密即可）` : ''}。已有密钥也可点「导入已有密钥」拖入文件或粘贴。`
    : '';
  body.querySelector('#ob-back2').addEventListener('click', showAccounts);
  body.querySelector('#ob-run').addEventListener('click', tryRun);
  body.querySelector('#ob-key-toggle').addEventListener('click', () => {
    const box = body.querySelector('#ob-key-box');
    box.hidden = !box.hidden;
    if (!box.hidden) body.querySelector('#ob-key-input')?.focus();
  });
  bindKeyDropzone(
    body.querySelector('#ob-key-drop'),
    body.querySelector('#ob-key-file'),
    body.querySelector('#ob-key-input'),
    body.querySelector('#ob-key-msg'),
  );
  body.querySelector('#ob-key-save').addEventListener('click', () => submitManualKey(false));
  body.querySelector('#ob-key-save-dec').addEventListener('click', () => submitManualKey(true));
  body.querySelector('#ob-finish').addEventListener('click', () => {
    if (state.mode === 'first') showNextSteps();   // 先看「接下来做什么」总览，再进主界面
    else finish();
  });
  body.querySelector('#ob-wx-recheck').addEventListener('click', async () => {
    try {
      const s = await fetchJSON('/api/status');
      state.wechatRunning = s.wechat_running;
      if (s.wechat_running) body.querySelector('#ob-wxwarn').hidden = true;
    } catch (e) { /* 保留警告框，用户可再试或离线继续 */ }
  });
  body.querySelector('#ob-wx-skip').addEventListener('click', () => {
    state.offlineConfirmed = true;
    body.querySelector('#ob-wxwarn').hidden = true;
    runExtract();
  });
  if (isMac) initMacosNosipCard();
}

async function initMacosNosipCard() {
  const envEl = body.querySelector('#ob-nosip-env');
  const runBtn = body.querySelector('#ob-nosip-run');
  const cancelBtn = body.querySelector('#ob-nosip-cancel');
  const cleanBtn = body.querySelector('#ob-nosip-clean');
  if (!envEl || !runBtn) return;

  try {
    const d = await fetchJSON('/api/macos/nosip/check');
    if (!body || !envEl.isConnected) return;
    if (d.stale_temp_count > 0 && cleanBtn) {
      cleanBtn.classList.remove('hidden');
      cleanBtn.textContent = `清理 ${d.stale_temp_count} 个残留副本`;
      cleanBtn.addEventListener('click', async () => {
        cleanBtn.disabled = true;
        await fetch('/api/macos/nosip/cleanup', { method: 'POST' });
        cleanBtn.classList.add('hidden');
      });
    }
    if (d.ready) {
      const sipTxt = d.sip_enabled === true ? '当前 SIP 已开启（本模式无需关闭）'
        : d.sip_enabled === false ? '当前 SIP 已关闭（本模式与标准模式均可使用）' : '环境检测通过';
      envEl.textContent = `已就绪：已找到官方微信 · LLDB 可用 · 可用空间 ${d.free_gb} GB · ${sipTxt}`;
      envEl.className = 'g-nosip-env';
      runBtn.disabled = false;
    } else {
      envEl.textContent = (d.issues && d.issues.join('；')) || d.reason || '当前环境暂不可用，可使用下方「导入已有密钥」。';
      envEl.className = 'g-nosip-env err';
      runBtn.disabled = true;
    }
  } catch (e) {
    if (envEl.isConnected) {
      envEl.textContent = `环境检测失败：${e.message}`;
      envEl.className = 'g-nosip-env err';
    }
  }

  runBtn.addEventListener('click', runMacosNosip);
  cancelBtn?.addEventListener('click', async () => {
    cancelBtn.disabled = true;
    cancelBtn.textContent = '正在取消并清理…';
    try { await fetch('/api/job/cancel', { method: 'POST' }); } catch (_) {}
  });
}

function runMacosNosip() {
  if (state.running || !state.account) return;
  state.running = true;
  const nosipBtn = body.querySelector('#ob-nosip-run');
  const cancelBtn = body.querySelector('#ob-nosip-cancel');
  const banner = body.querySelector('#ob-nosip-banner');
  const runBtn = body.querySelector('#ob-run');
  const finishBtn = body.querySelector('#ob-finish');
  const progress = body.querySelector('#ob-progress');
  const bar = progress?.querySelector('.bar');
  const logBox = body.querySelector('#ob-log');
  const resBox = body.querySelector('#ob-result');

  if (nosipBtn) nosipBtn.disabled = true;
  if (runBtn) runBtn.disabled = true;
  if (cancelBtn) { cancelBtn.classList.remove('hidden'); cancelBtn.disabled = false; cancelBtn.textContent = '取消取密'; }
  if (banner) { banner.classList.remove('hidden'); banner.innerHTML = '⏳ 正在准备临时微信副本（约 3~8 秒），请稍候，不要手动打开微信…'; }
  finishBtn.classList.add('hidden');
  progress.classList.remove('hidden');
  if (bar) bar.style.width = '10%';
  logBox.classList.remove('hidden');
  logBox.innerHTML = '';
  resBox.innerHTML = '';

  startJob({ mode: 'macos_nosip', db_dir: state.account.db_dir },
    (logs, job) => {
      if (!body || !logBox || !body.contains(logBox)) return;
      renderLog(logBox, logs);
      const prog = job && job.progress;
      if (prog && bar && prog.pct > 0) bar.style.width = `${Math.min(100, prog.pct)}%`;
      if (prog && prog.msg && banner) {
        banner.innerHTML = prog.pct >= 55 && prog.pct < 78
          ? `📱 <b>请立刻操作：</b>${esc(prog.msg)}`
          : `⏳ ${esc(prog.msg)}`;
      }
    },
    job => {
      if (!body || !resBox) return;
      state.running = false;
      progress.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (job.error) {
        if (banner) banner.innerHTML = `⚠️ ${esc(job.error)}`;
        resBox.innerHTML = `<span class="badge badge-none">取密未完成：${esc(job.error)}</span>`;
        if (nosipBtn) nosipBtn.disabled = false;
        if (runBtn) runBtn.disabled = false;
        if (state.mode === 'first') addSkipExit(resBox);
        return;
      }
      const accs = (job.report && job.report.accounts) || [];
      const mine = accs[0];
      if (banner) banner.classList.add('hidden');
      if (mine) {
        const full = mine.verified >= mine.total_salts;
        const dec = mine.decrypt;
        resBox.innerHTML =
          `<span class="badge ${full ? 'badge-full' : 'badge-part'}">密钥 ${mine.verified}/${mine.total_salts}</span>` +
          (dec ? ` <span class="badge badge-full">解密 ${dec.ok} 库（缓存 ${dec.cached || 0}）</span>` : '') +
          ' <span class="badge badge-full">临时副本已清理</span>';
      }
      if (runBtn) runBtn.classList.add('hidden');
      finishBtn.classList.remove('hidden');
      if (body.contains(resBox)) resBox.scrollIntoView({ block: 'nearest' });
    });
}

async function submitManualKey(andDecrypt) {
  if (state.running || !state.account) return;
  const input = body.querySelector('#ob-key-input');
  const msg = body.querySelector('#ob-key-msg');
  const btnSave = body.querySelector('#ob-key-save');
  const btnDec = body.querySelector('#ob-key-save-dec');
  const keyText = (input.value || '').trim();
  if (!keyText) {
    msg.textContent = '请先粘贴密钥内容';
    msg.className = 'g-manual-msg err';
    return;
  }
  btnSave.disabled = true;
  btnDec.disabled = true;
  msg.textContent = '正在校验密钥并派生各数据库密钥（约 1～3 秒）…';
  msg.className = 'g-manual-msg';
  try {
    const r = await fetch('/api/keys/import', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ key_text: keyText, db_dir: state.account.db_dir }),
    });
    const d = await r.json();
    if (!body || !msg || !body.contains(msg)) return;
    if (d.ok) {
      msg.textContent = d.message || `验证通过：${d.verified}/${d.total_salts}`;
      msg.className = 'g-manual-msg ok';
      state.account.keys_cached = d.verified;
      state.account.total_salts = d.total_salts;
      input.value = '';
      if (andDecrypt) {
        runDecryptOnly(d);
      }
    } else {
      msg.textContent = d.error || '密钥校验未通过';
      msg.className = 'g-manual-msg err';
    }
  } catch (e) {
    if (body && msg && body.contains(msg)) {
      msg.textContent = `导入失败：${e.message}`;
      msg.className = 'g-manual-msg err';
    }
  } finally {
    if (body && btnSave && body.contains(btnSave)) btnSave.disabled = false;
    if (body && btnDec && body.contains(btnDec)) btnDec.disabled = false;
  }
}

function runDecryptOnly(importInfo) {
  state.running = true;
  const runBtn = body.querySelector('#ob-run');
  const finishBtn = body.querySelector('#ob-finish');
  const progress = body.querySelector('#ob-progress');
  const logBox = body.querySelector('#ob-log');
  const resBox = body.querySelector('#ob-result');
  runBtn.disabled = true;
  finishBtn.classList.add('hidden');
  progress.classList.remove('hidden');
  logBox.classList.remove('hidden');
  logBox.innerHTML = '';
  resBox.innerHTML = '';
  startJob({ mode: 'decrypt', db_dir: state.account.db_dir },
    logs => { if (body && logBox && body.contains(logBox)) renderLog(logBox, logs); },
    job => {
      if (!body || !resBox) return;
      state.running = false;
      progress.classList.add('hidden');
      if (job.error) {
        resBox.innerHTML = `<span class="badge badge-none">解密失败：${esc(job.error)}</span>`;
        runBtn.disabled = false;
        if (state.mode === 'first') addSkipExit(resBox);
        return;
      }
      const accs = (job.report && job.report.accounts) || [];
      const mine = accs[0];
      const dec = mine && mine.decrypt;
      const v = importInfo ? importInfo.verified : (state.account.keys_cached || 0);
      const t = importInfo ? importInfo.total_salts : (state.account.total_salts || 0);
      const full = t > 0 && v >= t;
      resBox.innerHTML =
        (t ? `<span class="badge ${full ? 'badge-full' : 'badge-part'}">密钥 ${v}/${t}</span> ` : '') +
        (dec ? `<span class="badge badge-full">解密 ${dec.ok} 库（缓存 ${dec.cached || 0}）</span>` : '<span class="badge badge-full">解密完成</span>');
      runBtn.classList.add('hidden');
      finishBtn.classList.remove('hidden');
      if (body.contains(resBox)) resBox.scrollIntoView({ block: 'nearest' });
    });
}

function tryRun() {
  if (state.running || !state.account) return;
  if (state.wechatRunning === false && !state.offlineConfirmed) {
    body.querySelector('#ob-wxwarn').hidden = false;   // 卡片内联确认，替代 window.confirm
    return;
  }
  runExtract();
}

function runExtract() {
  state.running = true;
  const runBtn = body.querySelector('#ob-run');
  const finishBtn = body.querySelector('#ob-finish');
  const progress = body.querySelector('#ob-progress');
  const logBox = body.querySelector('#ob-log');
  const resBox = body.querySelector('#ob-result');
  runBtn.disabled = true;
  finishBtn.classList.add('hidden');
  progress.classList.remove('hidden');
  logBox.classList.remove('hidden');
  logBox.innerHTML = '';
  resBox.innerHTML = '';
  startJob({ mode: 'auto', db_dir: state.account.db_dir },
    // add 模式下可在运行中关闭向导：teardown 后 body/logBox 已解绑，
    // 回调必须整体静默丢弃，否则对 null 调 contains 直接抛 TypeError
    logs => { if (body && logBox && body.contains(logBox)) renderLog(logBox, logs); },
    job => {
      if (!body || !resBox) return;           // 向导已关闭，回调静默丢弃
      state.running = false;
      progress.classList.add('hidden');
      if (job.error) {
        resBox.innerHTML = `<span class="badge badge-none">提取失败：${esc(job.error)}</span>`;
        runBtn.disabled = false;              // 失败后允许直接重试
        // 失败出口：环境不满足（微信未在线 / 目录不可用 / 解密失败）时不再
        // 把用户永久锁在向导内，可跳过进主界面排障（日志/设置页均可达）
        if (state.mode === 'first') addSkipExit(resBox);
        return;
      }
      const accs = (job.report && job.report.accounts) || [];
      const mine = accs.find(a => state.account && a.db_dir === state.account.db_dir) || accs[0];
      if (mine) {
        const full = mine.verified >= mine.total_salts;
        const dec = mine.decrypt;
        resBox.innerHTML =
          `<span class="badge ${full ? 'badge-full' : 'badge-part'}">密钥 ${mine.verified}/${mine.total_salts}</span>` +
          (dec ? ` <span class="badge badge-full">解密 ${dec.ok} 库（缓存 ${dec.cached || 0}）</span>` : '');
      }
      runBtn.classList.add('hidden');         // 成功后主按钮切换为「完成」
      finishBtn.classList.remove('hidden');
      if (body.contains(resBox)) resBox.scrollIntoView({ block: 'nearest' });
    });
}

/* ── 屏 4（仅 first 模式）：接下来做什么 ────────────────────────
 * 提取成功后、进入主界面前的一屏总览：各页职责一句话 + 导出核心动线。
 * 提取成功即配置完成，所以进屏时就写 siwx-setup-done——用户哪怕在本屏
 * 直接关掉标签页，下次启动也不会被重新拉回完整向导（finish 里会再写
 * 一次，幂等）。首次进入主界面后壳层会接着放一轮分步导览（app.js），
 * 侧栏也有常驻「使用导览」入口可重看。 */
function showNextSteps() {
  state.screen = 'next';
  if (state.mode === 'first') setSetupDone();
  renderHead();
  const pages = [
    ['💬', '聊天查看', '浏览已解密的聊天记录，支持搜索与按时间跳转'],
    ['📦', '导出', '把会话打包成 JSON / Markdown / HTML 等文件——最常用'],
    ['🌅', '朋友圈', '浏览与导出朋友圈'],
    ['📊', '聊天统计', '消息量、活跃时段、高频联系人的数据概览'],
    ['📜', '日志', '每次任务的完整日志，出了问题先来这里看'],
    ['⚙️', '设置', '自动同步、隐私声明、账号与数据管理'],
  ];
  body.innerHTML = `
    <h2 class="g-title">配置完成，接下来做什么？</h2>
    <p class="dim g-desc">每个页面各管一摊；日常使用集中在「聊天查看」和「导出」两页。</p>
    <div class="ob-next-grid">
      ${pages.map(([ico, name, desc]) =>
        `<div class="ob-next-row"><span class="ob-next-ico" aria-hidden="true">${ico}</span>` +
        `<div class="ob-next-txt"><b>${name}</b><span>${desc}</span></div></div>`).join('')}
    </div>
    <div class="ob-next-flow">
      <div class="ob-next-flow-title">最重要的一条动线 —— 导出</div>
      <div class="ob-next-steps">选会话 <i>→</i> 配置格式 <i>→</i> 开始导出 <i>→</i> 完成后点「📂 打开目录」</div>
      <p class="dim">进入主界面后会有一轮高亮导览带你认一遍入口；忘了也可以随时点侧栏的「使用导览」重看。</p>
    </div>
    <div class="ob-actions">
      <button class="btn btn-primary" id="ob-enter">进入主界面 →</button>
    </div>`;
  body.querySelector('#ob-enter').addEventListener('click', finish);
}

/* ── 失败出口：暂时跳过，稍后配置 ──────────────────────────────
 * 跳过绝不伪装完成配置：只写独立的 siwx-setup-skipped，不写 siwx-setup-done；
 * app.js 据此放行进主界面（条款门禁对未确认者照常生效），侧栏常驻
 * 「引导未完成」入口可随时以 add 模式续跑，完成后再清除跳过标记。 */
function skipSetup() {
  if (state.mode !== 'first') return;
  localStorage.setItem('siwx-setup-skipped', '1');
  const cb = onCloseCb;
  teardown();
  cb && cb({ finished: false, skipped: true, account: null });
}

/** 在结果区追加跳过按钮（失败出口）；已存在则不重复加 */
function addSkipExit(box) {
  if (!box || box.querySelector('#ob-skip')) return;
  box.insertAdjacentHTML('beforeend',
    ' <button class="btn btn-sm" id="ob-skip">暂时跳过，稍后配置 →</button>');
  box.querySelector('#ob-skip').addEventListener('click', skipSetup);
}

function finish() {
  // first 模式完成配置；跳过后的续跑（completable 的 add 模式）完成即视为完成配置
  if (state.mode === 'first' || state.completable) setSetupDone();
  const cb = onCloseCb;
  teardown();
  cb && cb({ finished: true, account: state ? state.account?.wxid : null });
}

function close() {
  if (!closable || !ov) return;
  const cb = onCloseCb;
  const acc = state ? state.account?.wxid : null;
  teardown();
  cb && cb({ finished: false, account: acc });
}

function teardown() {
  if (escHandler) document.removeEventListener('keydown', escHandler, true);
  escHandler = null;
  // 运行中被关闭：任务还在飞，running 必须复位，否则再次打开时 tryRun 会一直拦住
  if (state) state.running = false;
  document.querySelector('.shell')?.removeAttribute('inert');
  if (ov) { ov.remove(); ov = null; card = null; body = null; }
}

/* ── 入口 ────────────────────────────────────────────────────── */
export function open(opts) {
  if (ov) return;
  state = {
    mode: opts.mode === 'add' ? 'add' : 'first',
    // 跳过后的续跑：add 模式完成提取也计为完成配置（app.js 传 !setupDone()）
    completable: !!opts.completable,
    screen: null, account: null, running: false, offlineConfirmed: false,
    accounts: [], manualAccounts: [], wechatRunning: null,
  };
  disclaimerVersion = opts.disclaimerVersion || '';
  closable = !!opts.closable;
  onCloseCb = opts.onClose || null;

  ov = document.createElement('div');
  ov.className = 'ob-overlay';
  ov.innerHTML = `
    <div class="ob-card">
      <div class="ob-head">
        <div class="ob-steps"></div>
        <button class="mini-btn ob-close" title="关闭向导" aria-label="关闭向导">✕</button>
      </div>
      <div class="ob-body"></div>
    </div>`;
  document.body.appendChild(ov);
  // 向导打开期间冻结壳层可达性：inert 让被遮住的菜单/账号卡不可聚焦、
  // 不可交互（键盘 Tab 也进不去），补齐导航冻结之外的焦点门禁
  document.querySelector('.shell')?.setAttribute('inert', '');
  card = ov.firstElementChild;
  body = card.querySelector('.ob-body');
  card.querySelector('.ob-close').addEventListener('click', close);
  if (closable) {
    escHandler = (ev) => { if (ev.key === 'Escape') { close(); ev.preventDefault(); } };
    document.addEventListener('keydown', escHandler, true);
  }
  if (state.mode === 'first') showDisclaimer();
  else showAccounts();
}
