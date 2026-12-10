/* 聊天查看 —— 微信风格气泡 + 时间轴 + 消息选择/复制。
   账号来自全局账号卡（SX.getAccount），本页不再自选；
   复制/提示统一走 SX.copyText / SX.toast；图片交互用事件委托，无内联事件。 */
import { openMenu, closeMenu } from '/widgets.js?v=2026100601';

const { esc, fetchJSON, fmtTs, fmtListTs, copyText, toast, getAccount, go } = window.SX;

let account = null;
let sessions = [];
let currentChat = null;
let officialOpen = false;
let foldedOpen = false;
let earliest = 0;
let earliestId = 0;      // 翻页游标第二分量：同一秒的消息按 local_id 续翻
let hasMore = false;
let hasNewer = false;    // 时间轴跳转后窗口之后（更新）的消息是否可继续加载
let ownerWxid = null;    // 服务端解析的本人展示 wxid（账号目录名可能带设备后缀）
let loading = false;
let loadedMessages = [];
// 请求代数守卫：fresh 加载（打开会话/跳转/刷新）递增序号，使仍在飞的
// 旧请求（滚动加载/上一次跳转）返回后直接丢弃，避免旧响应覆盖新页面
let loadSeq = 0;
let timelineMonths = [];
let timelineDayCache = new Map();
let selectionMode = false;
let selectedKeys = new Set();
let rangeAnchorKey = null;
let bottomFollow = null;
// ── 聊天内搜索/筛选（微信式查找聊天内容）──
let filterActive = false;   // 任一筛选条件生效即进入筛选模式：列表只显示匹配消息
let filterQ = '';           // 关键词（大小写不敏感）
let filterKind = '';        // 类型筛选：''=全部
let filterSender = '';      // 群聊按发言人筛选：''=全部
let filterTotal = 0;        // 最近一次筛选的匹配总数（服务端精确返回）
let filterError = '';       // 最近一次筛选的失败原因（'' = 正常）：消息区显示重试入口
let currentMembers = [];    // 当前群聊成员列表缓存
let globalSearchKeyHandler = null;
let globalSearchCache = null;
let globalSearchChatFilter = '';
// 头像 404 标记：失败过的头像不再反复请求（几百会话 = 几百次请求的风暴源）
const avaFailed = new Set();

// ── 近实时无感同步状态 ──
let liveTimer = null;
let livePollMs = 2500;
let liveVisHandler = null;
let liveFocusHandler = null;
let liveLastChatRev = -1;
let liveLastAlertRev = -1;
let liveEnabled = true;
let liveRefreshing = false;
let livePendingRev = -1;
let liveStatusCache = null;
let livePollInFlight = false;
let livePokeInFlight = false;

// ── 实时提醒中心状态 ──
let alertsConfig = null;
let alertsTab = 'rules';
let alertsScope = 'all';
let alertsWhitelist = new Set();
let alertsIgnore = new Set();
let alertBannerTimer = null;
let alertBannerEvent = null;

function el(id) { return document.getElementById(id); }

/** 页面存活哨兵：视图被下一次导航换掉后，仍在飞的异步回调必须就此止步，
 *  否则对已卸载元素 el(...).innerHTML 赋值会抛 null 错误（app.js 兜底横幅）。 */
function gone() { return !document.getElementById('chat-wrap'); }

const EMPTY_CTA = '<div class="c-empty">还没有解密产物<br>' +
  '<button class="btn btn-primary" id="c-go-guide" type="button">去添加账号</button></div>';

function bindGuideCta() {
  el('c-go-guide')?.addEventListener('click', () => window.__sxOnboarding?.open('add'));
}

/* 增量同步期间把会话列表换成一行状态。cancellable=true 时附取消入口：
 * 服务端 sync 分支在各账号间响应 /api/job/cancel（已完成账号的产物保留）。 */
function showSyncStatus(msg, cancellable) {
  if (gone()) return;
  el('c-sessions').innerHTML =
    `<div class="c-loading">${esc(msg)}${cancellable ? ' <button class="btn" id="c-sync-cancel" type="button">取消</button>' : ''}</div>`;
  el('c-sync-cancel')?.addEventListener('click', async () => {
    try {
      const r = await fetch('/api/job/cancel', {
        method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({ mode: 'sync' }),
      });
      const j = await r.json().catch(() => ({}));
      toast(r.ok ? '已请求取消，等当前账号收尾后停止' : (j.error || '取消失败'), !r.ok);
    } catch (e) {
      toast('取消失败：' + (e.message || e), true);
    }
  });
}

async function init() {
  account = getAccount();
  if (!account) {
    el('c-sessions').innerHTML = EMPTY_CTA;
    bindGuideCta();
    return;
  }

  el('c-search').addEventListener('input', () => renderSessions(el('c-search').value));
  el('c-back').addEventListener('click', () => el('chat-wrap').classList.remove('open'));
  el('c-refresh').addEventListener('click', async () => {
    const btn = el('c-refresh');
    btn.disabled = true;
    // 语境是当前账号，但服务端 sync 分支忽略账号、遍历全部微信数据目录
    // （审计 §4.2）——明示出来，多账号机器上不再显得"卡住"或"怎么这么久"。
    showSyncStatus('增量同步中（将同步全部账号）…');
    try {
      const r = await fetch('/api/run', {
        method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({ mode: 'sync', export_opts: { account } }),
      });
      if (r.status === 409) {
        const j = await r.json().catch(() => ({}));
        toast(j.error || '已有任务在运行，稍后再试', true);
        await loadSessions();              // 恢复列表，不再停留在一行字
        return;
      }
      if (!r.ok) throw new Error('启动失败');
      // 轮询到任务终态为止。旧实现数满 300 秒就当完成去渲染列表，多账号
      // 长任务会被静默截断（审计 §4.2）；瞬时网络失败按 SX.startJob 同款
      // 连续失败阈值放弃，避免一次抖动就永久卡死。
      let failStreak = 0;
      let job = null;
      while (true) {
        await new Promise(res => setTimeout(res, 1000));
        if (gone()) return;
        try {
          job = await (await fetch('/api/job')).json();
        } catch (e) {
          if (++failStreak >= 5) throw new Error('与后端失去联系，请刷新页面后重试');
          continue;
        }
        failStreak = 0;
        if (!job.running) break;
        if (job.logs && job.logs.length) {
          const entry = job.logs[job.logs.length - 1];
          const msg = String(entry.length >= 4 ? entry[3] : entry[1]);
          showSyncStatus(msg.substring(0, 60) + (msg.length > 60 ? '…' : ''), true);
        } else {
          showSyncStatus('增量同步中（将同步全部账号）…', true);
        }
      }
      if (job && job.error) toast(`增量同步失败：${job.error}`, true);
      else if (job && job.report && job.report.cancelled) {
        toast('增量同步已取消（已完成部分保留）');
      }
      await loadSessions();
      if (currentChat) {
        // 增量同步后重渲染：先记下浏览位置——原本贴底就跟底，否则记下
        // 视口顶部那条消息做锚点，渲染完按 key 滚回去（旧实现一律不跟底，
        // 于是从中间翻看的人被弹回窗口顶部）
        const box = el('c-msgs');
        const atBottom = !box ||
          box.scrollHeight - box.scrollTop - box.clientHeight < 40;
        const anchor = atBottom ? null : viewportAnchorKey(box);
        await Promise.all([loadMessages(true, { stick: atBottom }), loadTimeline()]);
        if (anchor) restoreScrollAnchor(anchor);
      }
      // 对齐实时同步版本号，避免手动刷新后立刻重复热刷
      try {
        const lst = await fetchJSON('/api/live-sync/status');
        if (!gone() && lst) {
          liveLastChatRev = Number(lst.chat_rev || 0);
          updateLivePill(lst);
        }
      } catch (e) { /* 忽略 */ }
    } catch (e) {
      if (!gone()) {
        el('c-sessions').innerHTML = `<div class="c-empty">刷新失败: ${esc(e.message)}</div>`;
        toast('刷新失败：' + (e.message || e), true);
      }
    } finally {
      if (!gone()) btn.disabled = false;
    }
  });
  el('c-select').addEventListener('click', () => setSelectionMode(true));
  el('c-live-toggle')?.addEventListener('click', toggleLiveSync);
  el('c-new-badge')?.addEventListener('click', onNewBadgeClick);
  el('c-cancel-select').addEventListener('click', () => setSelectionMode(false));
  el('c-copy-selected').addEventListener('click', copySelectedMessages);
  el('c-stats').addEventListener('click', openStatsModal);
  el('c-members')?.addEventListener('click', openMembersModal);
  el('c-media-wall')?.addEventListener('click', () => openChatLightbox({ showGrid: true }));
  el('c-global-search-btn')?.addEventListener('click', openGlobalSearchModal);
  el('c-revoke-btn')?.addEventListener('click', () => openToolModal('revokes'));
  el('c-contact-log-btn')?.addEventListener('click', () => openToolModal('contacts'));
  el('c-alerts-btn')?.addEventListener('click', openAlertsModal);
  bindExtraModals();
  loadAlertsConfig(true).catch(() => {});
  el('c-ai').addEventListener('click', () => {
    if (!currentChat) { toast('先在左侧打开一个会话', true); return; }
    sessionStorage.setItem('siwx-ai-preset', JSON.stringify({
      account,
      chat: currentChat.username,
      display: currentChat.display,
    }));
    location.hash = '#/ai';
  });
  el('c-daily')?.addEventListener('click', () => {
    if (!currentChat || !currentChat.is_group) {
      toast('请先在左侧打开一个群聊', true);
      return;
    }
    sessionStorage.setItem('siwx-daily-preset', JSON.stringify({
      account,
      chat: currentChat.username,
      display: currentChat.display,
    }));
    location.hash = '#/daily';
  });
  el('c-stats-close').addEventListener('click', closeStatsModal);
  el('c-stats-modal').addEventListener('click', (ev) => {
    if (ev.target === el('c-stats-modal')) closeStatsModal();
  });
  el('c-timeline-trigger').addEventListener('click', () => {
    el('c-timeline').classList.toggle('pinned');
  });

  // 跳转导出页并预选当前会话；若处于多选状态，把所选范围一并带过去
  el('c-export').addEventListener('click', () => {
    if (!currentChat) { toast('先在左侧打开一个会话', true); return; }
    const preset = { account, chat: currentChat.username, display: currentChat.display };
    if (selectionMode && selectedKeys.size) {
      const tss = [...selectedKeys]
        .map(k => messageByKey(k)).filter(Boolean)
        .map(m => m.ts || 0).filter(Boolean);
      if (tss.length) {
        const day = (ts) => {
          const d = new Date(ts * 1000);
          return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
        };
        preset.range = {
          start: day(Math.min(...tss)),
          end: day(Math.max(...tss)),
          count: selectedKeys.size,
        };
      }
    }
    sessionStorage.setItem('siwx-export-preset', JSON.stringify(preset));
    location.hash = '#/export';
  });

  // 消息区事件委托：复制单条、图片查看、选择/范围选择、多选范围菜单（右键 / 长按）
  el('c-msgs').addEventListener('click', async (ev) => {
    const sttBtn = ev.target.closest('.m-voice-stt-btn');
    if (sttBtn) {
      ev.stopPropagation();
      if (sttBtn.disabled || !currentChat) return;
      const lid = Number(sttBtn.dataset.lid) || 0;
      const ts = Number(sttBtn.dataset.ts) || 0;
      const svrid = sttBtn.dataset.svrid || '';
      const sender = sttBtn.dataset.sender || '';
      sttBtn.disabled = true;
      const oldTxt = sttBtn.textContent;
      sttBtn.textContent = '转写中…';
      try {
        const r = await fetch('/api/voice/transcribe', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({
            account,
            chat: currentChat.username,
            local_id: lid,
            svr_id: svrid,
            ts,
            sender,
          }),
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || !j.ok) throw new Error(j.error || '转写失败');
        const box = sttBtn.closest('.m-voice');
        let tx = box?.querySelector('.m-voice-tx');
        if (!tx && box) {
          tx = document.createElement('div');
          tx.className = 'm-voice-tx';
          box.appendChild(tx);
        }
        if (tx) tx.textContent = j.text || '（未识别到人声）';
        sttBtn.textContent = '↻ 重转';
        if (j.engine) toast(`转写完成（${j.engine}）`);
      } catch (e) {
        toast('语音转文字失败：' + (e.message || e), true);
        sttBtn.textContent = oldTxt;
      } finally {
        sttBtn.disabled = false;
      }
      return;
    }
    if (ev.target.closest('.c-load-newer')) {
      loadNewer();
      return;
    }
    // 多选模式下点击链接只做选中，不触发跳转
    if (selectionMode && ev.target.closest('a')) ev.preventDefault();
    const copyBtn = ev.target.closest('.m-copy');
    if (copyBtn) {
      ev.stopPropagation();
      const row = copyBtn.closest('.m-row');
      const msg = messageByKey(row?.dataset.key);
      if (msg) await copyWithFlash(copyBtn, messageCopyText(msg), '已复制');
      return;
    }
    const recOpenBtn = ev.target.closest('[data-open-record-key]');
    if (recOpenBtn && !selectionMode) {
      ev.stopPropagation();
      const msg = messageByKey(recOpenBtn.dataset.openRecordKey);
      if (msg && msg.record) openRecordModal(msg);
      return;
    }
    const img = ev.target.closest('.m-img, .m-record-img');
    if (img && !selectionMode) {
      const row = img.closest('.m-row[data-key]');
      const msg = row ? messageByKey(row.dataset.key) : null;
      const baseSrc = img.src;
      const hqSrc = baseSrc.includes('/media/rec/image')
        ? baseSrc.replace(/([?&])thumb=1(&|$)/, '$1thumb=0$2')
        : (baseSrc.includes('hq=1') ? baseSrc : (baseSrc + (baseSrc.includes('?') ? '&' : '?') + 'hq=1'));
      const dlSrc = hqSrc + (hqSrc.includes('?') ? '&' : '?') + 'download=1';
      openChatLightbox({
        directItem: {
          kind: 'image',
          id: msg?.id || 0,
          ts: msg?.ts || 0,
          sender: msg?.sender_name || msg?.sender || '',
          md5: img.dataset.md5 || msg?.md5 || '',
          bubble_md5: msg?.bubble_md5 || '',
          src: baseSrc,
          hqSrc,
          downloadSrc: dlSrc,
        },
      });
      return;
    }
    const finderImg = ev.target.closest('.m-finder-cover img');
    if (finderImg) {
      // 视频号卡片不承诺播放；点击封面看大图是唯一合理的后备操作
      window.open(finderImg.src, '_blank', 'noopener');
      return;
    }
    const row = ev.target.closest('.m-row[data-key]');
    if (!row || !selectionMode) return;
    toggleMessageSelection(row.dataset.key, ev.shiftKey);
  });
  // 图片加载失败：error 不冒泡，捕获阶段接管；重试 URL 放 dataset，
  // 不再用内联 onerror（兼容 CSP no-unsafe-inline），头像失败同时记入标记
  el('c-msgs').addEventListener('error', (ev) => {
    const img = ev.target;
    if (!img || img.tagName !== 'IMG') return;
    if (img.dataset.videoPoster !== undefined) {
      // 视频海报缺失（本机没有该视频文件）：隐藏 img，卡片走 CSS 暗色占位，
      // 播放按钮仍在——点击后 <video> 的 404 会给出明确文案
      img.classList.add('m-video-noposter');
      return;
    }
    if (img.dataset.ava !== undefined) {
      avaFailed.add(img.dataset.ava);
      img.remove();
    } else if (img.dataset.finder !== undefined) {
      // 视频号封面/头像加载失败（CDN 过期）：隐藏图片保留文字信息
      img.remove();
    } else if (img.dataset.sticker !== undefined) {
      // 动画表情加载失败（CDN 过期/离线）：回退为文字，不显示重试占位
      const span = document.createElement('span');
      span.className = 'm-sticker-text';
      span.textContent = '[动画表情]';
      img.replaceWith(span);
    } else if (img.dataset.fallbackSrc && img.dataset.fallbackUsed !== '1') {
      // 原图（fullmd5）未落盘时自动降级加载缩略图（thumbfullmd5）
      img.dataset.fallbackUsed = '1';
      img.dataset.retry = img.dataset.fallbackSrc;
      img.src = img.dataset.fallbackSrc;
    } else if (img.dataset.retry) {
      SX.imgFallback(img, img.dataset.retry);
    }
  }, true);
  // issue #34：缩略图标识。本机没有 _h 高清、只有 _t 缩略图的图（微信里从未
  // 点开过原图），加载完成后加角标提示——长边 ≤320px 是缩略图区间（实测
  // _t 约 120-260px，显示版一般 ≥600px）。load 不冒泡，与 error 同走捕获。
  el('c-msgs').addEventListener('load', (ev) => {
    const img = ev.target.closest('.m-img');
    if (!img || img.dataset.badged) return;
    if (!(img.naturalWidth > 0 && img.naturalWidth <= 320)) return;
    img.dataset.badged = '1';
    const badge = document.createElement('span');
    badge.className = 'm-img-badge';
    badge.textContent = '缩略图 · 在微信中点开原图后重新导出可得高清';
    (img.closest('.m-bubble') || img.parentElement)?.appendChild(badge);
  }, true);
  el('c-msgs').addEventListener('contextmenu', (ev) => {
    if (!selectionMode) return;
    const row = ev.target.closest('.m-row[data-key]');
    if (!row) return;
    ev.preventDefault();
    openRangeMenu(row.dataset.key, ev.clientX, ev.clientY);
  });
  // 视频气泡：点击 poster 换成 <video controls autoplay>（只有点开的视频才
  // 拉流量）。加载失败（文件不在本机）给出可操作按钮（切到微信 + 重试播放）
  el('c-msgs').addEventListener('click', (ev) => {
    if (selectionMode) return;
    handleVideoCardClick(ev);
  });
  // 触屏长按 500ms = 右键；菜单弹出后随后的 click 不再翻转选中
  let pressTimer = null;
  let suppressNextRowClick = false;
  el('c-msgs').addEventListener('touchstart', (ev) => {
    if (!selectionMode) return;
    const row = ev.target.closest('.m-row[data-key]');
    if (!row) return;
    const touch = ev.touches[0];
    pressTimer = setTimeout(() => {
      pressTimer = null;
      suppressNextRowClick = true;
      openRangeMenu(row.dataset.key, touch.clientX, touch.clientY);
    }, 500);
  }, { passive: true });
  const cancelPress = () => { if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; } };
  el('c-msgs').addEventListener('touchmove', cancelPress, { passive: true });
  el('c-msgs').addEventListener('touchend', (ev) => {
    cancelPress();
    // 长按刚弹出菜单时吞掉紧随的 click，防止菜单下方消息被误选中
    if (suppressNextRowClick) {
      ev.preventDefault();
      suppressNextRowClick = false;
    }
  });

  // 滚动到顶部自动加载更早消息；滚回底部时收起“有新消息”浮钮
  el('c-msgs').addEventListener('scroll', async () => {
    const box = el('c-msgs');
    const badge = el('c-new-badge');
    if (badge && !badge.classList.contains('hidden') && !hasNewer) {
      const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
      if (dist <= 40) {
        hideNewBadge();
        if (currentChat && !filterActive && !selectionMode && loadedMessages.length) {
          const last = loadedMessages[loadedMessages.length - 1];
          loadMessages(false, { after: last.ts || 0, afterId: last.id || 0, limit: 80 })
            .then(() => { if (!gone()) jumpToBottom(box); })
            .catch(() => {});
        }
      }
    }
    if (box.scrollTop <= 4 && hasMore && !loading && currentChat) {
      loading = true;
      const keep = box.scrollHeight;
      box.insertAdjacentHTML('afterbegin', '<div class="c-loading">加载更早消息…</div>');
      try {
        await loadMessages(false);
      } catch (e) {
        toast('加载更早消息失败：' + (e.message || e), true);
      } finally {
        const tip = box.querySelector('.c-loading');
        if (tip) tip.remove();
        // 锚定视口：直接赋值会被 scroll-behavior:smooth 拖成动画滚动
        const prev = box.style.scrollBehavior;
        box.style.scrollBehavior = 'auto';
        box.scrollTop = box.scrollHeight - keep;
        box.style.scrollBehavior = prev;
        loading = false;
      }
    }
  });

  el('c-msgs').addEventListener('click', (ev) => {
    if (!filterActive || selectionMode) return;
    const hit = ev.target.closest('.m-row');
    if (!hit || ev.target.closest('button, a, img, .m-copy')) return;
    jumpToTs(Number(hit.dataset.ts) || 0, hit.dataset.key || '')
      .catch(e => toast('跳转失败：' + (e.message || e), true));
  });
  bindFilterBar();

  await loadFaces();
  await loadSessions();
  startLiveSync();

  // 检查是否由 AI 助手等页面带着原话溯源目标跳转过来
  try {
    const raw = sessionStorage.getItem('siwx-chat-jump');
    if (raw) {
      sessionStorage.removeItem('siwx-chat-jump');
      const jp = JSON.parse(raw);
      if (jp && jp.chat) {
        await jumpToChatAndTs(jp.chat, Number(jp.ts) || 0, jp.display || '');
        if (jp.q && !jp.ts) {
          el('c-msg-q').value = jp.q;
          filterQ = jp.q;
          filterActive = true;
          runFilteredLoad();
        }
      }
    }
  } catch (e) { /* 忽略 */ }
}

async function loadSessions() {
  if (gone()) return;
  el('c-sessions').innerHTML = '<div class="c-loading">加载会话…</div>';
  officialOpen = false;
  try {
    const { sessions: ss } = await fetchJSON(
      `/api/chat/sessions?account=${encodeURIComponent(account)}`);
    if (gone()) return;
    sessions = ss;
    renderSessions('');
    if (el('c-sub') && !currentChat) el('c-sub').textContent = `${ss.length} 个会话`;
  } catch (e) {
    if (gone()) return;
    el('c-sessions').innerHTML = `<div class="c-empty">加载失败：${esc(e.message)}<br>` +
      '<button class="btn" id="c-sess-retry" type="button">重试</button></div>';
    el('c-sess-retry')?.addEventListener('click', loadSessions);
  }
}

function isOfficial(s) {
  return !!(s && (s.is_official || s.kind === 'official' || /^gh_/.test(s.username || '')));
}

function ownerUsername() {
  return /^wxid_.+_\d+$/.test(account || '') ? account.replace(/_\d+$/, '') : account;
}

function avatarImg(username) {
  if (avaFailed.has(username)) return '';
  const src = `/api/chat/avatar?account=${encodeURIComponent(account)}` +
              `&username=${encodeURIComponent(username)}`;
  // 失败由 #c-msgs 的捕获级 error 委托处理（记入 avaFailed 并移除）
  return `<img loading="lazy" src="${src}" data-ava="${esc(username)}" alt="">`;
}

function sessionRow(s, extra = '') {
  const initials = (s.display || s.username || '?').slice(0, 2).toUpperCase();
  const isGrp = s.is_group;
  const off = isOfficial(s);
  const selected = currentChat && currentChat.username === s.username;
  return `
    <div class="sess ${extra} ${selected ? 'sel' : ''}" data-u="${esc(s.username)}"
         tabindex="0" role="button" aria-label="会话 ${esc(s.display)}">
      <div class="ava"><span>${esc(initials)}</span>${avatarImg(s.username)}</div>
      <span class="name">${esc(s.display)}</span>
      <span class="prev">${esc(s.preview || '点击查看详情')}</span>
      <span class="tm">${fmtListTs(s.last_time)}</span>
      <span class="tag">${off ? '公众号' : (isGrp ? '群聊' : '')}</span>
    </div>`;
}

/** 搜索关键词解析：含正则元字符时按正则匹配（忽略大小写），纯文本按子串匹配。
 *  非法正则返回 bad，由调用方提示，避免输入 "([" 这类半截表达式时静默全空。 */
function compileKw(kw) {
  const k = (kw || '').trim();
  if (!k) return { type: 'none' };
  if (/[\\^$.*+?()[\]{}|]/.test(k)) {
    try { return { type: 're', re: new RegExp(k, 'i') }; }
    catch (e) { return { type: 'bad' }; }
  }
  return { type: 'sub', k: k.toLowerCase() };
}

function kwHit(s, ck) {
  if (ck.type === 'none') return true;
  if (ck.type === 'bad') return false;
  if (ck.type === 'sub') {
    return s.display.toLowerCase().includes(ck.k) || s.username.toLowerCase().includes(ck.k);
  }
  return ck.re.test(s.display || '') || ck.re.test(s.username || '');
}

function renderSessions(kw) {
  const ck = compileKw(kw);
  const kwActive = ck.type !== 'none';
  const visible = sessions.filter(s => kwHit(s, ck));
  const official = visible.filter(s => isOfficial(s));
  const folded = visible.filter(s => !isOfficial(s) && !!s.is_folded);
  const normal = visible.filter(s => !isOfficial(s) && !s.is_folded);
  const lines = [];
  if (folded.length) {
    const open = foldedOpen || kwActive;
    const latest = Math.max(...folded.map(s => s.last_time || 0));
    const latestChat = folded[0]?.display || '';
    lines.push(`
      <div class="sess sess-group ${open ? 'open' : ''}" data-group="folded"
           tabindex="0" role="button" aria-label="折叠的聊天分组，点击${open ? '收起' : '展开'}">
        <div class="ava"><span>折</span></div>
        <span class="name">折叠的聊天</span>
        <span class="prev">${folded.length} 个折叠的群聊${latestChat ? ` · ${esc(latestChat)}` : ''}</span>
        <span class="tm">${fmtListTs(latest)}</span>
        <span class="tag">${open ? '收起' : '展开'}</span>
      </div>`);
    if (open) lines.push(...folded.map(s => sessionRow(s, 'sess-official')));
  }
  if (official.length) {
    const open = officialOpen || kwActive;
    const latest = Math.max(...official.map(s => s.last_time || 0));
    lines.push(`
      <div class="sess sess-group ${open ? 'open' : ''}" data-group="official"
           tabindex="0" role="button" aria-label="公众号分组，点击${open ? '收起' : '展开'}">
        <div class="ava"><span>公</span></div>
        <span class="name">公众号</span>
        <span class="prev">${official.length} 个公众号/服务号 · 点击${open ? '收起' : '展开'}</span>
        <span class="tm">${fmtListTs(latest)}</span>
        <span class="tag">${open ? '收起' : '展开'}</span>
      </div>`);
    if (open) lines.push(...official.map(s => sessionRow(s, 'sess-official')));
  }
  lines.push(...normal.map(s => sessionRow(s)));
  el('c-sessions').innerHTML = lines.length ? lines.join('')
    : `<div class="c-empty">${ck.type === 'bad' ? '正则语法有误，请检查表达式' : '没有匹配的会话'}</div>`;
  el('c-sessions').querySelectorAll('.sess').forEach(n => {
    const activate = () => {
      if (n.dataset.group === 'folded') {
        foldedOpen = !foldedOpen;
        renderSessions(el('c-search').value);
        return;
      }
      if (n.dataset.group === 'official') {
        officialOpen = !officialOpen;
        renderSessions(el('c-search').value);
        return;
      }
      const s = sessions.find(x => x.username === n.dataset.u);
      if (s) openChat(s);
    };
    n.addEventListener('click', activate);
    // 键盘等价：Enter/Space 激活，列表行此前完全不可聚焦、无法用键盘选中
    n.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); }
    });
  });
}

async function openChat(s) {
  currentChat = s;
  earliest = 0;
  earliestId = 0;
  hasMore = false;
  hasNewer = false;
  ownerWxid = null;
  hideNewBadge();
  loadSeq++;               // 使切换会话前仍在飞的旧请求失效
  loadedMessages = [];
  setSelectionMode(false);
  el('chat-wrap').classList.add('open');
  el('c-title').textContent = s.display;
  el('c-sub').textContent = s.is_group ? '群聊 · 加载中' : '私聊 · 加载中';
  el('c-msgs').innerHTML = '<div class="c-loading">加载消息…</div>';
  el('c-select').disabled = false;
  el('c-stats').disabled = false;
  if (el('c-media-wall')) el('c-media-wall').disabled = false;
  el('c-ai').disabled = false;
  el('c-export').disabled = false;
  // 切换会话时重置群发言人筛选并按需拉取群成员
  filterSender = '';
  currentMembers = [];
  const memBtn = el('c-members');
  const dailyBtn = el('c-daily');
  const senderSel = el('c-sender-select');
  if (memBtn) {
    memBtn.classList.toggle('hidden', !s.is_group);
    memBtn.disabled = !s.is_group;
  }
  if (dailyBtn) {
    dailyBtn.classList.toggle('hidden', !s.is_group);
    dailyBtn.disabled = !s.is_group;
  }
  if (senderSel) {
    senderSel.classList.toggle('hidden', !s.is_group);
    senderSel.innerHTML = '<option value="">发言人：全部</option>';
    senderSel.value = '';
  }
  if (s.is_group) {
    loadGroupMembersForCurrent().catch(() => {});
  }
  try {
    await Promise.all([loadMessages(true, { stick: true }), loadTimeline()]);
  } catch (e) {
    if (gone()) return;
    el('c-msgs').innerHTML = `<div class="c-empty">加载失败：${esc(e.message)}<br>` +
      '<button class="btn" id="c-msgs-retry" type="button">重试</button></div>';
    el('c-msgs-retry')?.addEventListener('click', () => openChat(s));
    el('c-sub').textContent = `${s.is_group ? '群聊' : '私聊'} · 加载失败`;
  }
}

/** 让消息区立即回到底部。
 *  #c-msgs 有 scroll-behavior:smooth，直接赋值 scrollTop 会被 CSS
 *  拖成一场漫长的平滑滚动——看起来就是"没跳到底部"。这里临时
 *  关掉平滑行为瞬时贴底。 */
function jumpToBottom(box) {
  const prev = box.style.scrollBehavior;
  box.style.scrollBehavior = 'auto';
  box.scrollTop = box.scrollHeight;
  box.style.scrollBehavior = prev;
}

/** 打开会话后的"贴底跟随"：图片懒加载就位后内容高度还会持续增长，
 *  每次都把视口按回底部；用户一旦明显向上滚动（距底超过 2/3 视口）
 *  或发出滚轮/触摸手势，立即停止跟随让位给用户。 */
function startBottomFollow(box) {
  stopBottomFollow();
  let following = true;
  let pinning = false;
  const pin = () => {
    if (!following) return;
    pinning = true;
    jumpToBottom(box);
    requestAnimationFrame(() => { pinning = false; });
  };
  const onScroll = () => {
    if (!following || pinning) return;
    const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
    if (dist > box.clientHeight * 0.66) stopBottomFollow();
  };
  const onLoad = (ev) => { if (ev.target && ev.target.tagName === 'IMG') pin(); };
  const onGesture = () => stopBottomFollow();
  box.addEventListener('scroll', onScroll);
  box.addEventListener('load', onLoad, true);   // load 不冒泡，捕获阶段接
  box.addEventListener('wheel', onGesture, { passive: true });
  box.addEventListener('touchstart', onGesture, { passive: true });
  bottomFollow = {
    stop() {
      following = false;
      box.removeEventListener('scroll', onScroll);
      box.removeEventListener('load', onLoad, true);
      box.removeEventListener('wheel', onGesture);
      box.removeEventListener('touchstart', onGesture);
    },
  };
}

function stopBottomFollow() {
  if (bottomFollow) { bottomFollow.stop(); bottomFollow = null; }
}

/** 重载前列出视口顶部第一条消息的 key（用于刷新后恢复浏览位置）。 */
function viewportAnchorKey(box) {
  if (!box) return null;
  const top = box.getBoundingClientRect().top;
  for (const row of box.querySelectorAll('.m-row[data-key]')) {
    if (row.getBoundingClientRect().bottom > top) return row.dataset.key;
  }
  return null;
}

/** 重载后把锚点消息滚回视口顶部；锚点不在新窗口内则保持现状。 */
function restoreScrollAnchor(key) {
  const box = el('c-msgs');
  if (!box || !key) return;
  const target = box.querySelector(`.m-row[data-key="${CSS.escape(key)}"]`);
  if (!target) return;
  // #c-msgs 有 scroll-behavior:smooth，直接 scrollIntoView 会被拖成一场
  // 从顶部滑到锚点的动画；临时关掉平滑行为瞬时归位（与 jumpToBottom 同一手法）
  const prev = box.style.scrollBehavior;
  box.style.scrollBehavior = 'auto';
  target.scrollIntoView({ block: 'start' });
  box.style.scrollBehavior = prev;
}

async function loadMessages(fresh, opts = {}) {
  const s = currentChat;
  if (!s) return false;
  if (fresh) loadSeq++;               // fresh 加载使所有在飞旧请求失效
  const seq = loadSeq;
  const before = opts.before || (!fresh && earliest ? earliest : 0);
  // 游标为 (ts, localId) 组合：同一秒多条消息只按时间戳 `<` 翻页会被跳过
  const beforeId = (!fresh && !opts.before && before && earliestId) ? earliestId : 0;
  // 正向翻页（时间轴跳转后继续往后看）：游标取已载入的最后一条
  const after = opts.after || 0;
  const afterId = after ? (opts.afterId || 0) : 0;
  const limit = opts.limit || 80;
  const url = `/api/chat/messages?account=${encodeURIComponent(account)}` +
    `&chat=${encodeURIComponent(s.username)}` +
    (before ? `&before=${before}` : '') +
    (beforeId ? `&before_id=${beforeId}` : '') +
    (after ? `&after=${after}` : '') +
    (afterId ? `&after_id=${afterId}` : '') +
    `&limit=${limit}` +
    (filterActive && filterQ ? `&q=${encodeURIComponent(filterQ)}` : '') +
    (filterActive && filterKind ? `&kind=${encodeURIComponent(filterKind)}` : '') +
    (filterActive && filterSender ? `&sender=${encodeURIComponent(filterSender)}` : '');
  const data = await fetchJSON(url);
  if (gone() || seq !== loadSeq || s !== currentChat) return false;   // 过期响应，丢弃
  const box = el('c-msgs');
  ownerWxid = data.owner || ownerWxid;
  if (fresh) {
    selectedKeys.clear();
    rangeAnchorKey = null;
    loadedMessages = data.messages.slice();
    if (data.filtered) filterTotal = data.total || 0;
    filterError = '';        // 成功的筛选响应即清除失败态（含“先打开会话”的提示）
    const emptyText = filterActive
      ? '没有匹配的消息<br><span class="c-empty-sub">换个关键词或类型，退出筛选看全部</span>'
      : '这个会话没有消息';
    box.innerHTML = renderMessageList(loadedMessages) || `<div class="c-empty">${emptyText}</div>`;
    if (filterActive) {
      highlightMatches(box);
      // 计数用本次响应写回的 filterTotal：runFilteredLoad 在请求前刷过一次，
      // 不在这里再刷就会一直显示上一次（首次为 0）的数字
      updateFilterInfo();
    }
    if (opts.stick) {
      startBottomFollow(box);
      jumpToBottom(box);
      // 首屏图片尚未就位时高度还会变，下一帧再校准一次
      requestAnimationFrame(() => { if (bottomFollow) jumpToBottom(box); });
    } else {
      stopBottomFollow();
    }
  } else if (after) {
    // 正向追加：新消息接在尾部，视口跳到新内容
    const prevLast = loadedMessages[loadedMessages.length - 1];
    loadedMessages = mergeMessages(data.messages, loadedMessages);
    const added = data.messages.filter(m => prevLast && (m.ts > prevLast.ts ||
      (m.ts === prevLast.ts && (m.id || 0) > (prevLast.id || 0))));
    if (added.length) {
      box.insertAdjacentHTML('beforeend', renderMessageList(added));
      dedupeTimeChips(box);
      refreshSelectionUI();
    }
  } else {
    loadedMessages = mergeMessages(data.messages, loadedMessages);
    box.insertAdjacentHTML('afterbegin', renderMessageList(data.messages));
    dedupeTimeChips(box);
    refreshSelectionUI();
  }
  if (after) {
    hasNewer = !!data.has_more;          // 正向：has_more 表示还有更新的
  } else {
    // 反向/跳转：has_more 表示还有更早的；has_newer 由服务端判定
    // （跳转窗口的次日零点游标之后是否仍有消息）
    hasMore = data.has_more;
    hasNewer = fresh ? !!data.has_newer : hasNewer;
    earliest = loadedMessages.length ? loadedMessages[0].ts : earliest;
    earliestId = loadedMessages.length ? (loadedMessages[0].id || 0) : earliestId;
  }
  refreshNewerButton();
  updateSubtitle();
  return true;
}

/** 底部"加载之后的消息"按钮：时间轴跳转只载入窗口内消息，窗口之后
 *  （更新）的消息此前无入口可达——滑到底就断了。有更晚消息时渲染按钮。 */
function refreshNewerButton() {
  const box = el('c-msgs');
  if (!box) return;
  box.querySelectorAll('.c-newer').forEach(n => n.remove());
  if (hasNewer && loadedMessages.length) {
    box.insertAdjacentHTML('beforeend',
      '<div class="c-newer"><button class="c-load-newer" type="button">加载之后的消息 ↓</button></div>');
  }
}

async function loadNewer() {
  const box = el('c-msgs');
  const last = loadedMessages[loadedMessages.length - 1];
  if (!last || !hasNewer || loading || !currentChat) return;
  loading = true;
  box.insertAdjacentHTML('beforeend',
    '<div class="c-loading" id="newer-tip">加载之后的消息…</div>');
  try {
    await loadMessages(false, { after: last.ts || 0, afterId: last.id || 0 });
    jumpToBottom(box);
  } catch (e) {
    toast('加载失败: ' + (e.message || e), true);
  } finally {
    document.getElementById('newer-tip')?.remove();
    loading = false;
  }
}

// ── 聊天内搜索/筛选（微信式）────────────────────────────
// 关键词 + 类型双条件，任一生效即进入筛选模式；点结果气泡退出筛选，
// 跳回该消息的原文上下文（服务端游标定位，目标必在窗口内）。
function bindFilterBar() {
  const qInput = el('c-msg-q');
  if (!qInput) return;
  const apply = () => {
    filterQ = qInput.value.trim();
    filterSender = el('c-sender-select')?.value || '';
    if (filterQ || filterKind || filterSender) { filterActive = true; runFilteredLoad(); }
    else exitFilter(true);
  };
  qInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); apply(); }
    if (e.key === 'Escape') exitFilter(true);
  });
  el('c-sender-select')?.addEventListener('change', apply);
  el('c-msg-search').addEventListener('click', apply);
  el('c-filter-exit').addEventListener('click', () => exitFilter(true));
  el('c-kind-chips').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    el('c-kind-chips').querySelectorAll('.chip').forEach(n => n.classList.remove('on'));
    chip.classList.add('on');
    filterKind = chip.dataset.kind || '';
    filterQ = el('c-msg-q').value.trim();
    filterSender = el('c-sender-select')?.value || '';
    if (filterQ || filterKind || filterSender) { filterActive = true; runFilteredLoad(); }
    else exitFilter(true);
  });
}

function runFilteredLoad() {
  filterError = '';
  el('c-filter-exit').classList.remove('hidden');
  updateFilterInfo();
  if (!currentChat) {
    // 没开会话时 loadMessages 会直接返回 false（不是抛错），不拦就会停在这里的“搜索中…”
    filterError = '请先打开一个会话';
    el('c-msgs').innerHTML = '<div class="c-empty">先打开一个会话再搜索<br>' +
      '<button class="btn" id="c-filter-retry" type="button">重试</button></div>';
    el('c-filter-retry')?.addEventListener('click', () => runFilteredLoad());
    updateFilterInfo();
    return;
  }
  el('c-msgs').innerHTML = '<div class="c-loading">搜索中…</div>';
  const pending = loadMessages(true);
  const seq = loadSeq;      // loadMessages 已同步递增代数：过期失败不得覆盖新搜索
  pending.catch((e) => {
    if (gone() || seq !== loadSeq) return;
    filterError = (e && e.message) || String(e) || '未知错误';
    // 失败也不能停在“搜索中…”：消息区给空态 + 重试入口，筛选条保持原样，
    // 不静默切回未筛选列表
    el('c-msgs').innerHTML = `<div class="c-empty">搜索失败：${esc(filterError)}<br>` +
      '<button class="btn" id="c-filter-retry" type="button">重试</button></div>';
    el('c-filter-retry')?.addEventListener('click', () => runFilteredLoad());
    updateFilterInfo();
    toast('搜索失败: ' + filterError, true);
  });
}

function exitFilter(reload) {
  filterActive = false;
  filterQ = '';
  filterKind = '';
  filterSender = '';
  filterError = '';
  el('c-msg-q').value = '';
  if (el('c-sender-select')) el('c-sender-select').value = '';
  el('c-filter-exit').classList.add('hidden');
  el('c-filter-info').classList.add('hidden');
  el('c-kind-chips').querySelectorAll('.chip').forEach(n =>
    n.classList.toggle('on', !n.dataset.kind));
  if (reload && currentChat) {
    loadMessages(true, { stick: true }).catch(() => {});
  }
}

function updateFilterInfo() {
  const info = el('c-filter-info');
  if (!filterActive) { info.classList.add('hidden'); return; }
  if (filterError) {
    info.innerHTML = `搜索失败：${esc(filterError)} · 可重试或退出筛选`;
    info.classList.remove('hidden');
    return;
  }
  const parts = [];
  if (filterQ) parts.push(`“${esc(filterQ)}”`);
  if (filterSender) {
    const mem = currentMembers.find(m => m.username === filterSender);
    parts.push(`发言人：${esc(mem ? mem.display : filterSender)}`);
  }
  if (filterKind) {
    const chip = el('c-kind-chips').querySelector(`.chip[data-kind="${filterKind}"]`);
    if (chip) parts.push(chip.textContent);
  }
  info.innerHTML = `找到 <b>${filterTotal}</b> 条匹配（${parts.join(' · ') || '全部'}）` +
    ' · 点击消息查看上下文';
  info.classList.remove('hidden');
}

function highlightMatches(box) {
  if (!filterQ) return;
  const qLow = filterQ.toLowerCase();
  const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
  const targets = [];
  while (walker.nextNode()) {
    const n = walker.currentNode;
    if (n.parentElement.closest('.m-copy, .m-time-chip, .c-newer, button, a, script, style')) continue;
    if (n.nodeValue && n.nodeValue.toLowerCase().includes(qLow)) targets.push(n);
  }
  for (const n of targets) {
    const frag = document.createDocumentFragment();
    let rest = n.nodeValue;
    let idx = rest.toLowerCase().indexOf(qLow);
    while (idx !== -1) {
      if (idx) frag.append(rest.slice(0, idx));
      const mark = document.createElement('mark');
      mark.className = 'm-hit';
      mark.textContent = rest.slice(idx, idx + filterQ.length);
      frag.append(mark);
      rest = rest.slice(idx + filterQ.length);
      idx = rest.toLowerCase().indexOf(qLow);
    }
    if (rest) frag.append(rest);
    n.replaceWith(frag);
  }
}

async function jumpToTs(ts, key) {
  // 退出筛选并回到该消息上下文：加载 ts 之前的窗口（目标必在窗口内），
  // 再按 data-key 定位滚动 + 高亮闪烁；窗口之后的消息走"加载之后的消息"
  filterActive = false;
  filterQ = '';
  filterKind = '';
  filterSender = '';
  filterError = '';
  el('c-msg-q').value = '';
  if (el('c-sender-select')) el('c-sender-select').value = '';
  el('c-filter-exit').classList.add('hidden');
  el('c-filter-info').classList.add('hidden');
  el('c-kind-chips').querySelectorAll('.chip').forEach(n =>
    n.classList.toggle('on', !n.dataset.kind));
  const ok = await loadMessages(true, { before: ts + 1, limit: 80 });
  if (!ok) return;
  const box = el('c-msgs');
  const target = (key && box.querySelector(`.m-row[data-key="${CSS.escape(key)}"]`))
    || [...box.querySelectorAll('.m-row')].reverse()
      .find(n => (Number(n.dataset.ts) || 0) <= ts);
  if (target) {
    target.scrollIntoView({ block: 'center' });
    target.classList.add('m-flash');
    setTimeout(() => target.classList.remove('m-flash'), 1800);
  }
}

function mergeMessages(a, b) {
  const seen = new Set();
  return [...a, ...b].filter(m => {
    const k = msgKey(m);
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  }).sort((x, y) => (x.ts || 0) - (y.ts || 0) || (x.id || 0) - (y.id || 0));
}

function renderMessageList(msgs) {
  return msgs.map((m, i) => {
    const prev = i > 0 ? msgs[i - 1] : null;
    const showTime = !prev || (m.ts || 0) - (prev.ts || 0) > 300;
    return (showTime ? `<div class="m-time-chip">${fmtTs(m.ts)}</div>` : '') + bubble(m);
  }).join('');
}

/** 相邻去重时间 chip：一条 chip 只在它与上一条消息间隔 >300s 时保留。
 *  分批追加/前插后，批次接缝处会渲染出间隔很近的两个 chip。 */
function dedupeTimeChips(box) {
  let prevTs = null;
  let pendingChip = null;
  [...box.children].forEach(n => {
    if (n.classList.contains('m-time-chip')) { pendingChip = n; return; }
    const ts = Number(n.dataset?.ts || 0);
    if (pendingChip) {
      if (prevTs != null && ts - prevTs <= 300) pendingChip.remove();
      pendingChip = null;
    }
    if (n.classList.contains('m-row')) prevTs = ts;
  });
}

function avaHtml(username, letters) {
  return `<div class="m-ava"><span>${esc(letters)}</span>` + avatarImg(username) + `</div>`;
}

function voiceDuration(v) {
  const ms = Number(v && v.durationMs || 0);
  return ms > 0 ? `${(ms / 1000).toFixed(1)} 秒` : '语音';
}

function videoDuration(s) {
  // playlength 是秒（videomsg XML 属性）；0/缺省返回空串（角标不渲染）
  const n = Number(s || 0);
  if (!(n > 0)) return '';
  const mm = Math.floor(n / 60);
  const ss = Math.round(n % 60);
  return `${mm}:${String(ss).padStart(2, '0')}`;
}

function msgKey(m) {
  return `${m.ts || 0}:${m.id || 0}:${m.platformMessageId || ''}`;
}

function messageByKey(key) {
  return loadedMessages.find(m => msgKey(m) === key);
}

/* ── 小黄脸：与导出管线共用 siwx/wx_faces.py 素材表 ──────────────
 * 后端 /api/chat/faces 给名称表、/api/chat/face 给 PNG；
 * 正文/引用/系统消息里的已知 [表情名] 替换为内联图，未知名原样保留。 */
let faceNames = null;
async function loadFaces() {
  try {
    const d = await fetchJSON('/api/chat/faces');
    faceNames = new Set(d.names || []);
  } catch (e) {
    faceNames = new Set();               // 后端不支持时维持纯文本
  }
}
const FACE_TOKEN_RE = /\[[^\[\]\n]{1,20}\]/g;
function faceText(escaped) {
  if (!faceNames || !faceNames.size) return escaped;
  return escaped.replace(FACE_TOKEN_RE, tok => {
    const name = tok.slice(1, -1);
    if (!faceNames.has(name)) return tok;
    return `<img class="wx-face" alt="${tok}" title="${tok}"` +
           ` src="/api/chat/face?name=${encodeURIComponent(name)}">`;
  });
}

/** 复制用的纯文本：正文优先（保留 [表情名] 字面量）；媒体/特殊类型回退可读占位 */
function messageCopyText(m) {
  if (m.text) return m.text;
  const fallback = {
    image: '[图片]', file: '[文件]', voice: '[语音]', card: '[名片]',
    video: '[视频]', sticker: '[动画表情]', location: '[位置]', call: '[通话]',
    record: '[聊天记录]', channels: '[视频号卡片]',
  }[m.kind];
  return fallback || (m.link && m.link.url) || `[${m.type ?? '消息'}]`;
}

function fmtFileSize(bytes) {
  const n = Number(bytes || 0);
  if (!n || n <= 0) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function recMediaUrl(kind, recCtx, idx, extra = '') {
  if (!recCtx || !recCtx.recId || idx === undefined || idx === null) return '';
  const chatId = recCtx.recChat || (currentChat && currentChat.username) || '';
  if (!chatId) return '';
  return `/api/chat/media/rec/${kind}?account=${encodeURIComponent(account)}` +
         `&chat=${encodeURIComponent(chatId)}` +
         `&rec_id=${encodeURIComponent(recCtx.recId)}` +
         `&idx=${encodeURIComponent(idx)}` +
         `&ts=${encodeURIComponent(recCtx.recTs || 0)}` +
         (extra ? `&${extra}` : '');
}

function playVideoInCard(card, bustCache = false) {
  if (!card) return;
  const rawSrc = card.dataset.vsrc || '';
  if (!rawSrc) return;
  card.dataset.playing = '1';
  card.classList.remove('m-video-missed');
  const src = bustCache
    ? (rawSrc + (rawSrc.includes('?') ? '&' : '?') + `_r=${Date.now()}`)
    : rawSrc;
  const v = document.createElement('video');
  v.className = 'm-video-el';
  v.controls = true;
  v.autoplay = true;
  v.playsInline = true;
  v.preload = 'auto';
  v.src = src;
  v.addEventListener('error', () => {
    delete card.dataset.playing;
    card.classList.add('m-video-missed');
    const sizeTxt = card.dataset.vsize ? `（约 ${card.dataset.vsize}）` : '';
    const box = document.createElement('div');
    box.className = 'm-video-miss-box';
    const tip = document.createElement('div');
    tip.className = 'm-video-miss';
    tip.textContent = `视频尚未在本机缓存${sizeTxt}：在微信客户端点开播放一次后，点下方「重试播放」即可观看`;
    const ops = document.createElement('div');
    ops.className = 'm-video-miss-ops';
    const wxBtn = document.createElement('button');
    wxBtn.type = 'button';
    wxBtn.className = 'm-video-miss-btn primary';
    wxBtn.dataset.videoAction = 'wx';
    wxBtn.textContent = '切到微信';
    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.className = 'm-video-miss-btn';
    retryBtn.dataset.videoAction = 'retry';
    retryBtn.textContent = '重试播放';
    ops.append(wxBtn, retryBtn);
    box.append(tip, ops);
    card.replaceChildren(box);
  });
  card.replaceChildren(v);
}

function handleVideoCardClick(ev) {
  const actBtn = ev.target.closest('[data-video-action]');
  if (actBtn) {
    ev.preventDefault();
    ev.stopPropagation();
    const act = actBtn.dataset.videoAction;
    if (act === 'wx') {
      activateWeChatWindow();
    } else if (act === 'retry') {
      playVideoInCard(actBtn.closest('.m-video'), true);
    }
    return true;
  }
  const card = ev.target.closest('.m-video');
  if (!card || card.dataset.playing || card.classList.contains('m-video-missed')) return false;
  ev.preventDefault();
  playVideoInCard(card, false);
  return true;
}

/** 合并转发 / 微信收藏笔记子项渲染：文本 / 图片 / 视频 / 文件 / 嵌套记录分别处理。
 *  同时支持 fullmd5、原始消息回查与微信 4.x Rec 本地缓存目录（Img/V/F）。 */
function recordItemHtml(it, isNote = false, recCtx = null) {
  const t = it.time || (it.ts ? fmtTs(it.ts) : '');
  const time = t ? `<span class="rt">${esc(t)}</span>` : '';
  const sender = (!isNote || it.sender) ? `<span class="rs">${esc(it.sender || '')}</span>` : '';
  const hasRecIdx = recCtx && recCtx.recId && it.recIdx !== undefined && it.recIdx !== null;

  if (it.kind === 'image' && (it.md5 || (hasRecIdx && it.hasRecImg))) {
    const recImgUrl = hasRecIdx ? recMediaUrl('image', recCtx, it.recIdx, 'thumb=0') : '';
    let src = '';
    let fbAttr = '';
    if (it.md5) {
      const chatParam = encodeURIComponent(it.srcChat || currentChat.username);
      src = `/api/chat/media/image?account=${encodeURIComponent(account)}` +
            `&md5=${encodeURIComponent(it.md5)}` +
            (it.bubbleMd5 ? `&bubble_md5=${encodeURIComponent(it.bubbleMd5)}` : '') +
            `&chat=${chatParam}` +
            `&local_id=${it.srcLocalId || 0}&ts=${it.srcCreateTime || it.ts || 0}&hq=1`;
      const fbUrl = it.thumbMd5
        ? `/api/chat/media/image?account=${encodeURIComponent(account)}&md5=${encodeURIComponent(it.thumbMd5)}&chat=${chatParam}&local_id=${it.srcLocalId || 0}&ts=${it.srcCreateTime || it.ts || 0}`
        : recImgUrl;
      if (fbUrl) fbAttr = ` data-fallback-src="${esc(fbUrl)}"`;
    } else {
      src = recImgUrl;
    }
    const imgCls = isNote ? 'm-record-img m-note-img' : 'm-record-img';
    return `<div class="m-record-item m-record-media-item${isNote ? ' m-note-item' : ''}">` +
           `<div class="m-record-item-meta">${sender}${time}</div>` +
           `<img class="${imgCls}" loading="lazy" src="${src}" alt="图片" data-md5="${esc(it.md5 || '')}" data-retry="${esc(src)}"${fbAttr}>` +
           `</div>`;
  }

  if (it.kind === 'video' && (it.md5 || hasRecIdx)) {
    const vurl = it.md5
      ? `/api/chat/media/video?account=${encodeURIComponent(account)}&md5=${encodeURIComponent(it.md5)}`
      : recMediaUrl('video', recCtx, it.recIdx);
    const posterUrl = it.md5
      ? `${vurl}&thumb=1`
      : recMediaUrl('image', recCtx, it.recIdx, 'thumb=1');
    const dur = videoDuration(it.video && it.video.duration);
    const sz = fmtFileSize(it.video && it.video.size);
    const badgeParts = [dur, sz].filter(Boolean).join(' · ');
    const cacheTag = !it.md5
      ? (it.videoCached
          ? '<span class="m-video-tag ready">已缓存 · 可播放</span>'
          : '<span class="m-video-tag">未缓存 · 需微信点播</span>')
      : '';
    return `<div class="m-record-item m-record-media-item${isNote ? ' m-note-item' : ''}">` +
           `<div class="m-record-item-meta">${sender}${time}</div>` +
           `<div class="m-video" data-vsrc="${esc(vurl)}" data-vsize="${esc(sz)}" tabindex="0" role="button" aria-label="播放视频">` +
           `<img class="m-video-poster" loading="lazy" data-video-poster="1" src="${esc(posterUrl)}" alt="视频封面">` +
           `${cacheTag}` +
           `<span class="m-video-play"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span>` +
           (badgeParts ? `<span class="m-video-dur">${esc(badgeParts)}</span>` : '') +
           `</div></div>`;
  }

  if (it.kind === 'file' && hasRecIdx && it.recFileName) {
    const furl = recMediaUrl('file', recCtx, it.recIdx);
    const sz = fmtFileSize(it.file && it.file.size);
    return `<div class="m-record-item m-record-media-item${isNote ? ' m-note-item' : ''}">` +
           `<div class="m-record-item-meta">${sender}${time}</div>` +
           `<a class="m-record-file" href="${esc(furl)}" download="${esc(it.recFileName)}">` +
           `<span>📎</span><span class="m-record-file-name">${esc(it.title || it.recFileName)}</span>` +
           (sz ? `<span class="m-record-file-meta">${esc(sz)}</span>` : '') +
           `</a></div>`;
  }

  if (it.kind === 'record' && it.record) {
    return `<div class="m-record-item m-record-nested">${sender}` +
           `<div class="m-record-inner">${recordHtml(it.record, '', true)}</div>${time}</div>`;
  }
  const body = isNote ? (it.text || it.title || '') : (it.title || it.text || '');
  const txtCls = isNote ? 'rt-text rt-note-text' : 'rt-text';
  return `<div class="m-record-item${isNote ? ' m-note-item' : ''}">${sender}` +
         `<span class="${txtCls}">${faceText(esc(body))}</span>` + time + `</div>`;
}

/** 合并转发 / 微信收藏笔记（recordinfo）逐条展开的 HTML。 */
function recordHtml(rec, msgKeyStr = '', fullView = false) {
  const isNote = !!(rec && rec.is_note);
  const items = (rec && rec.items) || [];
  const recCtx = rec && rec.recId
    ? { recId: rec.recId, recChat: rec.recChat || (currentChat && currentChat.username) || '', recTs: rec.recTs || 0 }
    : null;
  const maxInline = (fullView || isNote) ? items.length : 4;
  const shown = items.slice(0, maxInline);
  const hiddenCount = Math.max(0, items.length - shown.length);
  const rows = shown.map(it => recordItemHtml(it, isNote, recCtx)).join('');
  const titleTxt = (rec && rec.title) || (isNote ? '微信笔记' : '聊天记录');
  const totalCnt = (rec && rec.count) || items.length;
  const footTxt = isNote
    ? `微信收藏笔记${items.length > 1 ? ` · 共 ${items.length} 项` : ''}`
    : `${totalCnt} 条消息`;
  const openBtn = (!fullView && msgKeyStr && items.length > 0)
    ? `<button type="button" class="m-record-open-btn" data-open-record-key="${esc(msgKeyStr)}">展开详情 ›</button>`
    : '';
  const moreBtn = (!fullView && msgKeyStr && hiddenCount > 0)
    ? `<button type="button" class="m-record-more-btn" data-open-record-key="${esc(msgKeyStr)}">还有 ${hiddenCount} 条，点击查看全部 ›</button>`
    : '';
  return `<div class="m-record${isNote ? ' m-note' : ''}">` +
    `<div class="m-record-head"><div class="m-record-title">${isNote ? '📝 ' : ''}${esc(titleTxt)}</div>${openBtn}</div>` +
    `<div class="m-record-items">${rows || '<div class="m-record-item"><span class="rt">子消息详情未包含在数据中</span></div>'}</div>` +
    `<div class="m-record-count"><span>${footTxt}</span>${moreBtn}</div></div>`;
}

function openRecordModal(msg) {
  const modal = el('c-record-modal');
  const titleEl = el('c-record-title');
  const subEl = el('c-record-sub');
  const bodyEl = el('c-record-body');
  if (!modal || !bodyEl || !msg || !msg.record) return;
  const rec = msg.record;
  const isNote = !!rec.is_note;
  const items = rec.items || [];
  const recCtx = rec.recId
    ? { recId: rec.recId, recChat: rec.recChat || (currentChat && currentChat.username) || '', recTs: rec.recTs || msg.ts || 0 }
    : null;
  if (titleEl) titleEl.textContent = rec.title || (isNote ? '微信笔记' : '聊天记录');
  const vidCnt = items.filter(x => x.kind === 'video').length;
  const cachedCnt = items.filter(x => x.kind === 'video' && (x.md5 || x.videoCached)).length;
  const subParts = [`共 ${rec.count || items.length} 条`];
  if (vidCnt > 0) subParts.push(`视频 ${vidCnt} 个（本机已缓存 ${cachedCnt} 个）`);
  if (subEl) subEl.textContent = subParts.join(' · ');
  bodyEl.innerHTML = items.length
    ? items.map(it => recordItemHtml(it, isNote, recCtx)).join('')
    : '<div class="c-empty">子消息详情未包含在数据中</div>';
  modal.classList.remove('hidden');
}

function bubble(m) {
  if (m.type === 10000 || m.type === 10002) {
    const orig = m.revoked_original && m.revoked_original.text
      ? `<div class="m-revoke-orig">↩️ 撤回前原内容：${faceText(esc(m.revoked_original.text))}</div>`
      : '';
    return `<div class="m-row sys" data-key="${esc(msgKey(m))}" data-ts="${m.ts || 0}"><div class="m-bubble">${faceText(esc(m.text))}</div>${orig}<button class="m-copy">复制</button></div>`;
  }
  const who = m.is_me ? 'me' : '';
  // 本人头像用服务端解析的 owner wxid：账号目录名可能带设备后缀，
  // 直接用 ownerUsername() 剥不干净（微信 4.x 后缀是十六进制段）
  const avaUser = m.is_me ? (ownerWxid || ownerUsername())
                          : (m.sender_wxid || currentChat.username);
  const ava = `<div class="cell-ava">${avaHtml(avaUser, (m.sender_name || '?').slice(0, 2).toUpperCase())}</div>`;
  const name = (!m.is_me && currentChat && currentChat.is_group && m.sender_name)
    ? `<div class="m-name">${esc(m.sender_name)}</div>` : '';
  let inner = '';
  if (m.render) {
    inner = SX.renderNodes(m.render);
  } else if (m.kind === 'quote' && m.quote) {
    inner = `<div class="m-quote"><div class="m-quote-n">${esc(m.quote.displayname)}</div>` +
            `<div class="m-quote-t">${faceText(esc(m.quote.content))}</div></div>` + faceText(esc(m.text));
  } else if (m.kind === 'channels' && m.channels) {
    // 视频号卡片：还原客户端可见信息（作者/描述/封面），播放不强求
    const ch = m.channels;
    const dur = ch.duration
      ? `<span class="m-finder-dur">${Math.floor(ch.duration / 60)}:${String(ch.duration % 60).padStart(2, '0')}</span>`
      : '';
    const cover = ch.cover
      ? `<div class="m-finder-cover"><img loading="lazy" src="${esc(ch.cover)}" alt="" data-finder="1"><span class="m-finder-play">▶</span>${dur}</div>`
      : '';
    const desc = ch.desc ? `<div class="m-finder-desc">${esc(ch.desc)}</div>` : '';
    const ava = ch.avatar
      ? `<img class="m-finder-ava" loading="lazy" src="${esc(ch.avatar)}" alt="" data-finder="1">` : '';
    const author = ch.nickname
      ? `<div class="m-finder-author">${ava}视频号 · ${esc(ch.nickname)}${ch.mediaCount > 1 ? ` · ${ch.mediaCount} 个视频` : ''}</div>` : '';
    inner = `<div class="m-finder">${cover}<div class="m-finder-body">${desc}${author}</div></div>`;
  } else if (m.record) {
    // 合并转发（appmsg type=19 recordinfo）：气泡内展示精炼预览，支持点击展开独立阅读大窗
    inner = recordHtml(m.record, msgKey(m), false);
  } else if (m.kind === 'link' && m.link) {
    // 与 common.js/renderer.js 同一白名单：http(s)/相对/锚点原样；裸域名补 https://；
    // 其余（javascript:、data: 等）丢弃，避免拼接出的伪协议被当可点击链接执行。
    const raw = (m.link.url || '').trim();
    const full = /^(https?:|\/|\.\/|\.\.\/|#)/i.test(raw)
      ? raw
      : (/^[\w.-]+\.[a-z]{2,}(?::\d+)?(?:[/?#]|$)/i.test(raw) ? 'https://' + raw : '');
    let host = '';
    try { host = new URL(full).hostname; } catch (e) {}
    // desc（如「"xx"邀请你加入群聊"群名"…」）此前整段丢弃 → 邀请卡只剩标题
    // 没有群名（用户实测反馈）。截断 120 字防长摘要撑爆气泡。
    const ldesc = (m.link.desc || '').trim();
    const descHtml = ldesc ? `<div class="m-link-desc">${esc(ldesc.slice(0, 120))}</div>` : '';
    inner = full
      ? `<div class="m-link"><a href="${esc(full)}" target="_blank" rel="noreferrer">${esc(m.link.title)}</a>` +
        descHtml +
        (host ? `<div class="m-link-host">${esc(host)}</div>` : '') + `</div>`
      : `<div class="m-link">${esc(m.link.title)}${descHtml}</div>`;
  } else if (m.kind === 'voice') {
    const base = `/api/chat/media/voice?account=${encodeURIComponent(account)}` +
                 `&chat=${encodeURIComponent(currentChat.username)}` +
                 `&local_id=${m.id || 0}&svr_id=${encodeURIComponent(m.platformMessageId || '')}&ts=${m.ts || 0}`;
    const wav = base + '&format=wav';
    const silk = base + '&format=silk';
    const tx = m.transcript ? `<div class="m-voice-tx">${esc(m.transcript)}</div>` : '';
    const sttLabel = m.transcript ? '↻ 重转' : '📝 转文字';
    inner = `<div class="m-voice"><span>${esc(voiceDuration(m.voice))}</span>` +
            `<audio controls preload="none" src="${wav}"></audio>` +
            `<button type="button" class="m-voice-stt-btn" data-lid="${m.id || 0}" data-ts="${m.ts || 0}" data-svrid="${esc(m.platformMessageId || '')}" data-sender="${esc(m.sender_wxid || '')}">${sttLabel}</button>` +
            `<a href="${silk}" download="voice_${m.id || 'msg'}.silk">下载 SILK</a>${tx}</div>`;
  } else if (m.kind === 'video') {
    // 4.x 视频明文直存（msg/video/<月>/<md5>.mp4）：缩略图 poster，点击才换成
    // <video>——列表里几十个视频不能一进来就拉流量。本机无文件时 video 端点
    // 404 → error 委托显示"未在本机"占位（从未点开播放/已被微信清理）
    const vurl = `/api/chat/media/video?account=${encodeURIComponent(account)}` +
                 `&md5=${encodeURIComponent(m.md5 || '')}`;
    const dur = videoDuration(m.video && m.video.duration);
    inner = `<div class="m-video" data-vsrc="${esc(vurl)}" tabindex="0" role="button" aria-label="播放视频">` +
            `<img class="m-video-poster" loading="lazy" data-video-poster="1" src="${esc(vurl)}&thumb=1" alt="视频">` +
            `<span class="m-video-play"><svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span>` +
            (dur ? `<span class="m-video-dur">${esc(dur)}</span>` : '') +
            `</div>`;
  } else if (m.kind === 'image') {
    // hq=1：本地有 _h 高清原图时直接取高清（issue #34）。此前聊天页按默认
    // 排序取"聊天显示版"（实测中位 38KB vs 高清 437KB），画面发糊；本地
    // 回环无带宽代价，浏览器按气泡宽度缩放显示
    const src = `/api/chat/media/image?account=${encodeURIComponent(account)}` +
                (m.md5 ? `&md5=${encodeURIComponent(m.md5)}` : '') +
                (m.bubble_md5 ? `&bubble_md5=${encodeURIComponent(m.bubble_md5)}` : '') +
                `&chat=${encodeURIComponent(currentChat.username)}` +
                `&local_id=${m.id || 0}&ts=${m.ts || 0}&hq=1`;
    // 失败重试由捕获级 error 委托接管，重试 URL 放 data-retry（不带 r 参数，
    // imgFallback 会自行拼缓存穿透参数）；点击查看大图由 click 委托处理
    inner = `<img class="m-img" loading="lazy" src="${src}" alt="图片" data-retry="${esc(src)}">`;
  } else if (m.kind === 'sticker') {
    if (m.sticker && m.sticker.url) {
      // 动画表情：本地 Emoticon 缓存是微信私有封装解不开，走 CDN 直链
      // （/media/sticker 内置腾讯域名白名单；加载失败回退 [动画表情] 文案）
      const ssrc = `/api/chat/media/sticker?account=${encodeURIComponent(account)}` +
                   `&md5=${encodeURIComponent(m.md5 || '')}` +
                   `&url=${encodeURIComponent(m.sticker.url)}`;
      inner = `<img class="m-img m-sticker" loading="lazy" src="${ssrc}"` +
              ` alt="动画表情" data-sticker="1">`;
    } else {
      inner = '[动画表情]';
    }
  } else {
    inner = faceText(esc(m.text));
  }
  let quoteHtml = '';
  if (m.quote && m.kind !== 'quote') {
    quoteHtml = `<div class="m-quote"><div class="m-quote-n">${esc(m.quote.displayname)}</div>` +
                `<div class="m-quote-t">${esc(m.quote.content)}</div></div>`;
  }
  const selected = selectedKeys.has(msgKey(m));
  return `
    <div class="m-row ${who} ${selected ? 'selected' : ''}" data-key="${esc(msgKey(m))}" data-ts="${m.ts || 0}">
      <div class="m-check">✓</div>
      ${ava}
      <div class="cell-body">
        ${name}
        <div class="m-bubble">${quoteHtml}${inner}</div>
        <div class="m-time">${fmtTs(m.ts)}</div>
      </div>
      <button class="m-copy" title="复制这条消息">复制</button>
    </div>`;
}

async function loadTimeline() {
  if (!currentChat) return;
  const chat = currentChat.username;      // 快速切换会话时丢弃过期响应
  const list = el('c-timeline-list');
  list.innerHTML = '<div class="tl-empty">正在生成月份索引…</div>';
  timelineDayCache.clear();
  try {
    const data = await fetchJSON(`/api/chat/timeline?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(chat)}`);
    if (gone() || !currentChat || currentChat.username !== chat) return;
    timelineMonths = data.months || [];
    renderTimelineMonths();
  } catch (e) {
    if (gone() || !currentChat || currentChat.username !== chat) return;
    list.innerHTML = `<div class="tl-empty">时间轴加载失败：${esc(e.message)}</div>`;
  }
}

function renderTimelineMonths() {
  const list = el('c-timeline-list');
  if (!timelineMonths.length) {
    list.innerHTML = '<div class="tl-empty">这个会话暂无可跳转消息</div>';
    return;
  }
  list.innerHTML = timelineMonths.map(m => `
    <section class="tl-month" data-month="${esc(m.month)}">
      <button class="tl-month-btn" type="button" title="展开 ${esc(m.month)}">
        <span class="tl-dot"></span><span class="tl-month-label">${esc(monthLabel(m.month))}</span>
        <span class="tl-count">${m.count}</span><span class="tl-chevron">›</span>
      </button>
      <div class="tl-days"><div class="tl-days-inner"></div></div>
    </section>`).join('');

  list.querySelectorAll('.tl-month').forEach(section => {
    const open = () => expandTimelineMonth(section);
    section.querySelector('.tl-month-btn').addEventListener('click', () => {
      if (section.classList.contains('open')) section.classList.remove('open');
      else open();
    });
    // 悬停只展开已缓存月份；未缓存月份需点击展开——否则扫一遍时间轴
    // 会对每个月各打出一次聚合查询（实测 3 秒 30+ 条请求）
    section.addEventListener('mouseenter', () => {
      if (timelineDayCache.has(section.dataset.month)) expandTimelineMonth(section);
    }, { once: false });
  });
}

async function expandTimelineMonth(section) {
  if (!currentChat || !section) return;
  const month = section.dataset.month;
  document.querySelectorAll('.tl-month.open').forEach(n => {
    if (n !== section && !el('c-timeline').classList.contains('pinned')) n.classList.remove('open');
  });
  section.classList.add('open');
  const inner = section.querySelector('.tl-days-inner');
  if (timelineDayCache.has(month)) {
    renderTimelineDays(inner, timelineDayCache.get(month));
    return;
  }
  if (section.dataset.loading === '1') return;
  section.dataset.loading = '1';
  inner.innerHTML = '<div class="tl-empty">加载日期…</div>';
  try {
    const data = await fetchJSON(`/api/chat/timeline?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(currentChat.username)}&month=${encodeURIComponent(month)}`);
    if (gone() || !section.isConnected) return;
    const days = data.days || [];
    timelineDayCache.set(month, days);
    renderTimelineDays(inner, days);
  } catch (e) {
    if (gone() || !section.isConnected) return;
    inner.innerHTML = `<div class="tl-empty">加载失败</div>`;
  } finally {
    section.dataset.loading = '0';
  }
}

function renderTimelineDays(inner, days) {
  inner.innerHTML = days.length ? days.map(d => `
    <button class="tl-day" type="button" data-ts="${d.first_ts || 0}" data-day="${esc(d.day)}" title="${esc(d.day)} · ${d.count} 条">
      <span>${esc(d.day.slice(8))}日</span><b>${d.count}</b>
    </button>`).join('') : '<div class="tl-empty">该月没有消息</div>';
  inner.querySelectorAll('.tl-day').forEach(btn => {
    // 跳转目标传日期字符串而非 first_ts——first_ts 是"当天第一条消息"时刻，
    // 以它 +24h 当窗口终点会把次日上午的消息算进窗口
    btn.addEventListener('click', () => jumpToTime(btn.dataset.day || ''));
  });
}

function monthLabel(month) {
  // 展示格式与全站统一为 YYYY-MM（时间轴月份标题；原「YYYY年M月」是页内
  // 自拼的另一套写法）。仍做一次补零规整，防上游改口径时出现 2026-1
  const [year, mon] = String(month || '').split('-');
  return year ? `${year}-${String(Number(mon) || 1).padStart(2, '0')}` : '';
}

async function jumpToTime(day) {
  if (!currentChat || !day) return;
  // 由日期字符串计算次日零点（本机时区，与服务端 strftime localtime 语义
  // 一致）作为跳转窗口终点。原实现 endOfDay = first_ts + 24h 实际是
  // "当天第一条消息时刻 + 24 小时"：当天首条消息若发于 10:00，窗口会覆盖
  // 次日凌晨到上午的消息，次日上午消息多时当天内容被整个挤出窗口
  // （new Date 对 dd+1 的进月/进年由 Date 自动处理）。
  const [yy, mm, dd] = String(day).split('-').map(Number);
  if (!yy || !mm || !dd) return;
  const endOfDay = Math.floor(new Date(yy, mm - 1, dd + 1).getTime() / 1000);
  // 跳转期间置 loading 并清 hasMore，阻止滚动监听器在此期间再发出带旧
  // 游标的加载请求，与跳转请求形成三方竞态
  loading = true;
  hasMore = false;
  el('c-msgs').innerHTML = '<div class="c-loading">正在跳转到所选时间…</div>';
  earliest = 0;
  try {
    await loadMessages(true, { before: endOfDay, limit: 80 });
  } catch (e) {
    if (!gone()) {
      el('c-msgs').innerHTML = `<div class="c-empty">跳转失败：${esc(e.message)}<br>` +
        '<button class="btn" id="c-jump-retry" type="button">重试</button></div>';
      el('c-jump-retry')?.addEventListener('click', () => jumpToTime(day));
      toast('跳转失败：' + (e.message || e), true);
    }
    return;
  } finally {
    loading = false;
  }
  const target = [...el('c-msgs').querySelectorAll('.m-row[data-ts]')]
    .find(n => Number(n.dataset.ts || 0) >= tsOfTarget(day)) || el('c-msgs').querySelector('.m-row[data-ts]');
  if (target) {
    target.classList.add('jump-hit');
    target.scrollIntoView({ behavior: 'smooth', block: 'center' });
    setTimeout(() => target.classList.remove('jump-hit'), 1400);
    recenterAfterImages(target);   // 图片懒加载会挤偏落点，加载后重新居中
  }
}

/** 当天零点（本地时区）时间戳，跳转定位用：窗口按"次日零点前"取，
 *  命中的第一条应 >= 当天零点。 */
function tsOfTarget(day) {
  const [yy, mm, dd] = String(day).split('-').map(Number);
  return Math.floor(new Date(yy, mm - 1, dd).getTime() / 1000);
}

/** 跳转定位靠一次性 scrollIntoView，而消息图片懒加载完成后内容高度
 *  持续变化，滚动结束时目标行已被挤离原位。这里对目标行附近尚未加载
 *  的图片改为立即加载，每次加载完成后把目标行重新滚回视野中心
 *  （与打开会话的贴底跟随同思路）；4 秒后停止。 */
function recenterAfterImages(target) {
  const box = el('c-msgs');
  const recenter = () => target.scrollIntoView({ block: 'center', behavior: 'auto' });
  const rows = [target];
  let sib = target.previousElementSibling;
  for (let n = 0; sib && n < 8; n++) { rows.push(sib); sib = sib.previousElementSibling; }
  sib = target.nextElementSibling;
  for (let n = 0; sib && n < 8; n++) { rows.push(sib); sib = sib.nextElementSibling; }
  let pending = 0;
  const timer = setTimeout(stop, 4000);
  function stop() { clearTimeout(timer); recenter(); }
  rows.forEach(row => {
    row.querySelectorAll('img[loading="lazy"]').forEach(img => {
      img.loading = 'eager';
      if (!img.complete) {
        pending++;
        img.addEventListener('load', onImg, { once: true });
        img.addEventListener('error', onImg, { once: true });
      }
    });
  });
  function onImg() {
    recenter();
    if (--pending <= 0) stop();
  }
  if (!pending) stop();
}

function setSelectionMode(on) {
  selectionMode = !!on;
  if (!selectionMode) {
    selectedKeys.clear();
    rangeAnchorKey = null;
  }
  el('chat-wrap')?.classList.toggle('selecting', selectionMode);
  el('c-select')?.classList.toggle('hidden', selectionMode);
  el('c-copy-selected')?.classList.toggle('hidden', !selectionMode);
  el('c-cancel-select')?.classList.toggle('hidden', !selectionMode);
  refreshSelectionUI();
}

function toggleMessageSelection(key, range) {
  if (!key) return;
  if (range && rangeAnchorKey) {
    const a = loadedMessages.findIndex(m => msgKey(m) === rangeAnchorKey);
    const b = loadedMessages.findIndex(m => msgKey(m) === key);
    if (a >= 0 && b >= 0) {
      const [lo, hi] = a < b ? [a, b] : [b, a];
      for (let i = lo; i <= hi; i++) selectedKeys.add(msgKey(loadedMessages[i]));
    }
  } else if (selectedKeys.has(key)) {
    selectedKeys.delete(key);
    rangeAnchorKey = key;
  } else {
    selectedKeys.add(key);
    rangeAnchorKey = key;
  }
  refreshSelectionUI();
}

function refreshSelectionUI() {
  el('c-msgs')?.querySelectorAll('.m-row[data-key]').forEach(row => {
    row.classList.toggle('selected', selectedKeys.has(row.dataset.key));
  });
  const n = selectedKeys.size;
  const btn = el('c-copy-selected');
  if (btn) {
    btn.textContent = n ? `复制所选 ${n}` : '复制所选';
    btn.disabled = !n;
  }
  // 多选状态下把导出按钮变成「导出所选」，让范围联动可见
  const ex = el('c-export');
  if (ex) ex.textContent = (selectionMode && n) ? `导出所选 ${n}` : '导出';
}

/* ── 多选范围菜单（微信式「选择以上 / 以下」）────────────────── */
function rangeSelect(key, dir, add) {
  const idx = loadedMessages.findIndex(m => msgKey(m) === key);
  if (idx < 0) return;
  const lo = dir === 'above' ? 0 : idx;
  const hi = dir === 'above' ? idx : loadedMessages.length - 1;
  for (let i = lo; i <= hi; i++) {
    const k = msgKey(loadedMessages[i]);
    if (add) selectedKeys.add(k);
    else selectedKeys.delete(k);
  }
  rangeAnchorKey = key;
  refreshSelectionUI();
}

function openRangeMenu(key, x, y) {
  const idx = loadedMessages.findIndex(m => msgKey(m) === key);
  if (idx < 0) return;
  const picked = selectedKeys.has(key);
  const items = [
    { label: picked ? '取消选择这条' : '选择这条', onClick: () => toggleMessageSelection(key, false) },
    { label: '选择以上（含这条）', disabled: idx === 0, onClick: () => rangeSelect(key, 'above', true) },
    { label: '选择以下（含这条）', disabled: idx === loadedMessages.length - 1, onClick: () => rangeSelect(key, 'below', true) },
    { label: '取消以上', disabled: idx === 0, onClick: () => rangeSelect(key, 'above', false) },
    { label: '取消以下', disabled: idx === loadedMessages.length - 1, onClick: () => rangeSelect(key, 'below', false) },
    { label: `全选已载入（${loadedMessages.length} 条）`, onClick: () => {
        loadedMessages.forEach(m => selectedKeys.add(msgKey(m)));
        refreshSelectionUI();
      } },
  ];
  if (selectedKeys.size) {
    items.push({ label: '清空已选', onClick: () => { selectedKeys.clear(); rangeAnchorKey = null; refreshSelectionUI(); } });
  }
  if (hasMore) {
    items.push({ note: '更早的消息还没载入，范围仅对已载入部分生效；向上滚动可加载更早消息。' });
  }
  openMenu(items, x, y);
}

async function copySelectedMessages() {
  const picked = loadedMessages.filter(m => selectedKeys.has(msgKey(m)));
  if (!picked.length) return;
  await copyWithFlash(el('c-copy-selected'), picked.map(messageCopyText).join('\n'), '已复制所选');
}

/** SX.copyText + 按钮闪字反馈；失败走全局 toast（不再 window.alert） */
async function copyWithFlash(btn, text, doneText) {
  try {
    await copyText(text);
    flashButton(btn, doneText || '已复制');
  } catch (e) {
    toast('复制失败：' + (e.message || e), true);
  }
}

function flashButton(btn, text) {
  if (!btn) return;
  // 1 秒内重复闪字（如多选连点多条）：复位到基础文案再闪，避免「已复制」被当成基础文案永久残留
  if (btn._flashTimer) {
    clearTimeout(btn._flashTimer);
    btn.textContent = btn._flashBase ?? btn.textContent;
  }
  btn._flashBase = btn._flashBase ?? btn.textContent;
  btn.textContent = text;
  btn.classList.add('copied');
  btn._flashTimer = setTimeout(() => {
    btn._flashTimer = null;
    btn.textContent = btn._flashBase;
    delete btn._flashBase;
    btn.classList.remove('copied');
  }, 1000);
}

function updateSubtitle() {
  if (!currentChat) return;
  const type = currentChat.is_group ? '群聊' : '私聊';
  let more = '';
  if (hasMore && hasNewer) more = ' · 两侧都有未载入消息';
  else if (hasMore) more = ' · 向上滚动加载更早';
  else if (hasNewer) more = ' · 点击底部按钮加载之后的消息';
  el('c-sub').textContent = `${type} · 已载入 ${loadedMessages.length} 条${more}`;
}

/* ── 会话统计弹层：Esc 关闭 ───────────────────────────────────── */
let statsModalPrevFocus = null;
let statsModalKeyHandler = null;

async function openStatsModal() {
  if (!currentChat) return;
  const modal = el('c-stats-modal');
  const body = el('c-stats-body');
  statsModalPrevFocus = document.activeElement;
  modal.classList.remove('hidden');
  el('c-stats-close').focus();
  if (statsModalKeyHandler) document.removeEventListener('keydown', statsModalKeyHandler);
  statsModalKeyHandler = (ev) => {
    if (ev.key === 'Escape') { ev.preventDefault(); closeStatsModal(); }
  };
  document.addEventListener('keydown', statsModalKeyHandler);
  body.innerHTML = '<div class="c-loading">正在统计这个会话…</div>';
  try {
    const d = await fetchJSON(`/api/chat/stats?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(currentChat.username)}`);
    if (gone() || modal.classList.contains('hidden')) return;
    body.innerHTML = renderStats(d);
  } catch (e) {
    if (!gone()) body.innerHTML = `<div class="c-empty">统计失败：${esc(e.message)}</div>`;
  }
}

function closeStatsModal() {
  el('c-stats-modal').classList.add('hidden');
  if (statsModalKeyHandler) {
    document.removeEventListener('keydown', statsModalKeyHandler);
    statsModalKeyHandler = null;
  }
  if (statsModalPrevFocus && statsModalPrevFocus.isConnected) statsModalPrevFocus.focus();
  statsModalPrevFocus = null;
}

function renderStats(d) {
  const typeRows = (d.types || []).slice(0, 8).map(x =>
    `<div class="stat-line"><span>${esc(x.label)}</span><b>${x.count}</b></div>`).join('');
  return `
    <div class="stat-grid">
      <div class="stat-card"><span>消息总数</span><b>${d.total || 0}</b></div>
      <div class="stat-card"><span>我发送</span><b>${d.sent || 0}</b></div>
      <div class="stat-card"><span>对方/群成员</span><b>${d.received || 0}</b></div>
      <div class="stat-card"><span>活跃天数</span><b>${d.active_days || 0}</b></div>
    </div>
    <div class="stat-section">
      <div class="stat-title">时间跨度</div>
      <p>${fmtTs(d.first_ts)} — ${fmtTs(d.last_ts)}</p>
      <p>最活跃日期：${esc(d.busiest_day?.day || '-')}（${d.busiest_day?.count || 0} 条）</p>
      <p>最活跃时段：${d.busiest_hour == null ? '-' : `${d.busiest_hour}:00`} 左右</p>
    </div>
    <div class="stat-section">
      <div class="stat-title">类型分布</div>
      ${typeRows || '<p class="dim">暂无类型数据</p>'}
    </div>`;
}

/* ── 近实时无感同步：状态胶囊 + 静默列表刷新 + 底部平滑追加 ─────────── */
function showNewBadge() {
  const b = el('c-new-badge');
  if (b) b.classList.remove('hidden');
}

function hideNewBadge() {
  const b = el('c-new-badge');
  if (b) b.classList.add('hidden');
}

async function onNewBadgeClick() {
  hideNewBadge();
  if (!currentChat) return;
  if (selectionMode) setSelectionMode(false);
  if (filterActive) {
    exitFilter(false);
  }
  try {
    await Promise.all([loadMessages(true, { stick: true }), loadTimeline()]);
  } catch (e) {
    toast('加载最新消息失败：' + (e.message || e), true);
  }
}

function fmtLiveSyncTime(ts) {
  if (!ts) return '尚未产生新同步';
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (diff < 10) return '刚刚';
  if (diff < 60) return `${diff} 秒前`;
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  return fmtTs(ts);
}

function updateLivePill(st) {
  if (gone() || !st) return;
  liveStatusCache = st;
  liveEnabled = !!st.enabled;
  const btn = el('c-live-toggle');
  if (!btn) return;
  const txt = btn.querySelector('.live-txt');
  const hasErr = !!(st.enabled && st.last_error);
  const syncing = !!(st.enabled && st.syncing);

  btn.classList.toggle('on', !!st.enabled && !hasErr);
  btn.classList.toggle('syncing', syncing);
  btn.classList.toggle('err', hasErr);
  btn.setAttribute('aria-pressed', st.enabled ? 'true' : 'false');

  if (!st.enabled) {
    if (txt) txt.textContent = '暂停';
    btn.title = '实时自动同步已暂停（点击恢复开启）';
  } else if (hasErr) {
    if (txt) txt.textContent = '异常';
    btn.title = `${st.last_error}（点击可尝试重新探测或暂停）`;
  } else {
    const fast = !!st.fast_mode;
    if (txt) txt.textContent = fast ? '极速' : '实时';
    const lastStr = fmtLiveSyncTime(st.last_sync_at);
    const wxStr = st.wechat_running ? '微信运行中' : '等待微信启动';
    const modeStr = fast ? '极速监听已开启（约 1 秒内捕获新红包与关键词）' : '实时自动同步已开启';
    btn.title = `${modeStr}（${wxStr} · 上次更新：${lastStr}）\n点击可暂停`;
  }
  syncLivePollInterval(!!(st.enabled && st.fast_mode));
}

function syncLivePollInterval(fast) {
  const want = fast ? 1200 : 2500;
  if (want === livePollMs || !liveTimer) return;
  livePollMs = want;
  clearInterval(liveTimer);
  liveTimer = setInterval(() => pollLiveSync(false), livePollMs);
}

async function toggleLiveSync() {
  const btn = el('c-live-toggle');
  if (!btn) return;
  // 若当前处于权限报错状态，点击先弹窗给出清晰指引并立刻重试探测一次
  if (liveStatusCache && liveStatusCache.enabled && liveStatusCache.permission_denied) {
    toast(liveStatusCache.last_error, true);
    pokeLiveSync();
    return;
  }
  const target = !liveEnabled;
  btn.disabled = true;
  try {
    const r = await fetch('/api/live-sync/config', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ enabled: target }),
    });
    const st = await r.json().catch(() => null);
    if (!r.ok || !st) throw new Error((st && st.error) || '设置失败');
    updateLivePill(st);
    toast(target ? '已开启实时自动同步' : '已暂停实时自动同步');
    if (target) {
      pokeLiveSync();
    }
  } catch (e) {
    toast('切换实时同步失败：' + (e.message || e), true);
  } finally {
    if (!gone()) btn.disabled = false;
  }
}

async function refreshSessionsSilently() {
  if (gone() || !account) return { currentUpdated: false };
  const listEl = el('c-sessions');
  const prevScrollTop = listEl ? listEl.scrollTop : 0;
  const prevChatUser = currentChat ? currentChat.username : null;
  const prevLastTime = currentChat ? (currentChat.last_time || 0) : 0;
  const prevPreview = currentChat ? (currentChat.preview || '') : '';

  const { sessions: ss } = await fetchJSON(
    `/api/chat/sessions?account=${encodeURIComponent(account)}`);
  if (gone()) return { currentUpdated: false };

  sessions = ss || [];
  let currentUpdated = false;
  if (prevChatUser) {
    const freshChat = sessions.find(x => x.username === prevChatUser);
    if (freshChat) {
      if ((freshChat.last_time || 0) > prevLastTime || (freshChat.preview || '') !== prevPreview) {
        currentUpdated = true;
      }
      currentChat = freshChat;
    }
  } else if (el('c-sub')) {
    el('c-sub').textContent = `${sessions.length} 个会话`;
  }

  const kw = el('c-search') ? el('c-search').value : '';
  renderSessions(kw);
  if (listEl) listEl.scrollTop = prevScrollTop;
  return { currentUpdated };
}

async function refreshCurrentChatSilently(sessionUpdated) {
  if (gone() || !currentChat) return;
  const box = el('c-msgs');
  if (!box) return;

  // 多选或筛选模式绝不打断用户当前视图
  if (filterActive || selectionMode) {
    if (sessionUpdated) showNewBadge();
    return;
  }

  const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
  const atBottom = !hasNewer && dist <= 80;

  if (!atBottom) {
    // 用户正在上方翻阅历史消息：不跳滚动条，只亮起右下角轻提示
    if (sessionUpdated) showNewBadge();
    return;
  }

  // 用户在底部：优先使用 after 游标做零闪烁平滑追加
  if (loadedMessages.length > 0) {
    const beforeCount = loadedMessages.length;
    const last = loadedMessages[loadedMessages.length - 1];
    const ok = await loadMessages(false, {
      after: last.ts || 0,
      afterId: last.id || 0,
      limit: 80,
    });
    if (ok && !gone() && loadedMessages.length > beforeCount) {
      hideNewBadge();
      startBottomFollow(box);
      jumpToBottom(box);
      requestAnimationFrame(() => { if (!gone() && bottomFollow) jumpToBottom(box); });
      loadTimeline().catch(() => {});
    }
  } else if (sessionUpdated) {
    const ok = await loadMessages(true, { stick: true });
    if (ok && !gone()) {
      hideNewBadge();
      loadTimeline().catch(() => {});
    }
  }
}

async function applyLiveRev(nextChatRev) {
  if (liveRefreshing) {
    livePendingRev = Math.max(livePendingRev, nextChatRev);
    return;
  }
  liveRefreshing = true;
  liveLastChatRev = nextChatRev;
  try {
    const { currentUpdated } = await refreshSessionsSilently();
    if (!gone()) {
      await refreshCurrentChatSilently(currentUpdated);
    }
  } catch (e) {
    // 静默刷新失败不弹出打扰用户的报错横幅，等下一拍自愈
  } finally {
    liveRefreshing = false;
    if (!gone() && livePendingRev > liveLastChatRev) {
      const pending = livePendingRev;
      livePendingRev = -1;
      applyLiveRev(pending);
    }
  }
}

function handleLiveStatus(st, isInit) {
  if (gone() || !st) return;
  updateLivePill(st);
  const rev = Number(st.chat_rev || 0);
  const arev = Number(st.alert_rev || 0);
  if (isInit || liveLastChatRev < 0) {
    liveLastChatRev = rev;
    liveLastAlertRev = arev;
    return;
  }
  if (rev > liveLastChatRev) {
    applyLiveRev(rev);
  }
  if (arev > liveLastAlertRev) {
    liveLastAlertRev = arev;
    onNewAlertCaptured();
  }
}

async function pollLiveSync(isInit = false) {
  if (gone()) return;
  if (!isInit && document.hidden) return;
  if (livePollInFlight) return;
  livePollInFlight = true;
  try {
    const st = await fetchJSON('/api/live-sync/status', { timeout: 6000 });
    handleLiveStatus(st, isInit);
  } catch (e) { /* 后端瞬时抖动或超时静默忽略 */ } finally {
    livePollInFlight = false;
  }
}

async function pokeLiveSync() {
  if (gone() || !liveEnabled || livePokeInFlight) return;
  livePokeInFlight = true;
  try {
    const st = await fetchJSON('/api/live-sync/poke', { method: 'POST', timeout: 6000 });
    if (st) handleLiveStatus(st, false);
  } catch (e) { /* 静默忽略 */ } finally {
    livePokeInFlight = false;
  }
}

function startLiveSync() {
  stopLiveSync();
  liveLastChatRev = -1;
  liveLastAlertRev = -1;
  livePendingRev = -1;
  livePollMs = 2500;
  pollLiveSync(true);
  liveTimer = setInterval(() => pollLiveSync(false), livePollMs);
  liveVisHandler = () => {
    if (!document.hidden && !gone()) pokeLiveSync();
  };
  liveFocusHandler = () => {
    if (!document.hidden && !gone()) pokeLiveSync();
  };
  document.addEventListener('visibilitychange', liveVisHandler);
  window.addEventListener('focus', liveFocusHandler);
}

function stopLiveSync() {
  if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
  livePollInFlight = false;
  livePokeInFlight = false;
  if (liveVisHandler) {
    document.removeEventListener('visibilitychange', liveVisHandler);
    liveVisHandler = null;
  }
  if (liveFocusHandler) {
    window.removeEventListener('focus', liveFocusHandler);
    liveFocusHandler = null;
  }
}

/* ── 页内沉浸式媒体灯箱（缩放/旋转/拖拽/翻页/视频倍速/实况照片/媒体墙） ── */
let lbItems = [];
let lbIdx = 0;
let lbZoom = 1;
let lbRot = 0;
let lbPanX = 0;
let lbPanY = 0;
let lbGridOpen = false;
let lbLivePlaying = false;
let lbLiveMuted = true;
let lbKeyHandler = null;
let lbBound = false;

function _buildLbUrls(it) {
  if (it.src && it.hqSrc) return it;
  if (it.kind === 'video') {
    const base = `/api/chat/media/video?account=${encodeURIComponent(account)}&md5=${encodeURIComponent(it.md5 || '')}`;
    return Object.assign({}, it, {
      src: base,
      thumbSrc: base + '&thumb=1',
      hqSrc: base,
      downloadSrc: base + '&download=1',
    });
  }
  const base = `/api/chat/media/image?account=${encodeURIComponent(account)}` +
    `&md5=${encodeURIComponent(it.md5 || '')}` +
    (it.bubble_md5 ? `&bubble_md5=${encodeURIComponent(it.bubble_md5)}` : '') +
    `&chat=${encodeURIComponent(currentChat?.username || '')}` +
    `&local_id=${it.id || 0}&ts=${it.ts || 0}`;
  return Object.assign({}, it, {
    src: base,
    thumbSrc: base,
    hqSrc: base + '&hq=1',
    downloadSrc: base + '&hq=1&download=1',
  });
}

function _applyLbTransform() {
  const img = el('c-lb-viewport')?.querySelector('img');
  if (img) {
    img.style.transform = `translate(${lbPanX}px, ${lbPanY}px) scale(${lbZoom}) rotate(${lbRot}deg)`;
  }
  const zt = el('c-lb-zoom-txt');
  if (zt) zt.textContent = `${Math.round(lbZoom * 100)}%`;
}

function _resetLbTransform() {
  lbZoom = 1; lbRot = 0; lbPanX = 0; lbPanY = 0;
  _applyLbTransform();
}

function _renderLbCurrent() {
  const vp = el('c-lb-viewport');
  if (!vp) return;
  const it = lbItems[lbIdx];
  const prevBtn = el('c-lb-prev');
  const nextBtn = el('c-lb-next');
  if (prevBtn) prevBtn.disabled = lbIdx <= 0;
  if (nextBtn) nextBtn.disabled = lbIdx >= lbItems.length - 1;

  if (!it) {
    vp.innerHTML = '<div style="color:rgba(255,255,255,.65);font-size:13px">该会话暂无可预览的图片或视频</div>';
    el('c-lb-title').textContent = '媒体预览';
    el('c-lb-sub').textContent = '';
    return;
  }

  lbLivePlaying = false;
  _resetLbTransform();

  const who = it.sender || currentChat?.display || '';
  const tm = it.ts ? fmtTs(it.ts) : '';
  el('c-lb-title').textContent = who || (it.kind === 'video' ? '视频预览' : '图片预览');
  el('c-lb-sub').textContent = `${tm}${tm ? ' · ' : ''}${lbIdx + 1} / ${lbItems.length}`;

  const saveA = el('c-lb-save');
  if (saveA) saveA.href = it.downloadSrc || it.hqSrc || it.src;

  const isVid = it.kind === 'video';
  const hasLive = !isVid && !!it.live_src;
  el('c-lb-speed')?.classList.toggle('hidden', !isVid);
  el('c-lb-live')?.classList.toggle('hidden', !hasLive);
  el('c-lb-mute')?.classList.toggle('hidden', !hasLive);
  el('c-lb-zout')?.classList.toggle('hidden', isVid);
  el('c-lb-zin')?.classList.toggle('hidden', isVid);
  el('c-lb-reset')?.classList.toggle('hidden', isVid);
  el('c-lb-rot')?.classList.toggle('hidden', isVid);
  el('c-lb-zoom-txt')?.classList.toggle('hidden', isVid);

  if (isVid) {
    const v = document.createElement('video');
    v.src = it.hqSrc || it.src;
    v.controls = true;
    v.autoplay = true;
    v.playsInline = true;
    const spd = el('c-lb-speed');
    if (spd) v.playbackRate = Number(spd.value) || 1;
    vp.replaceChildren(v);
  } else {
    const img = document.createElement('img');
    img.src = it.hqSrc || it.src;
    img.alt = '图片预览';
    img.addEventListener('error', () => {
      if (img.src !== it.src) img.src = it.src;
    }, { once: true });
    vp.replaceChildren(img);
  }
}

function _toggleLbLivePlay() {
  const it = lbItems[lbIdx];
  if (!it || !it.live_src) return;
  const vp = el('c-lb-viewport');
  const btn = el('c-lb-live');
  if (!vp) return;
  lbLivePlaying = !lbLivePlaying;
  btn?.classList.toggle('on', lbLivePlaying);
  if (lbLivePlaying) {
    const v = document.createElement('video');
    v.src = it.live_src;
    v.autoplay = true;
    v.loop = true;
    v.muted = lbLiveMuted;
    v.playsInline = true;
    v.controls = true;
    vp.replaceChildren(v);
  } else {
    _renderLbCurrent();
  }
}

function _renderLbGrid() {
  const grid = el('c-lb-grid');
  if (!grid) return;
  if (!lbItems.length) {
    grid.innerHTML = '<div style="color:rgba(255,255,255,.6);padding:32px;text-align:center">这个会话暂时没有图片或视频</div>';
    return;
  }
  grid.innerHTML = lbItems.map((it, idx) => {
    const src = it.thumbSrc || it.src;
    const tag = it.kind === 'video'
      ? `<span class="c-lb-thumb-tag">▶ ${esc(videoDuration(it.duration) || '视频')}</span>`
      : '';
    const live = it.live_src ? '<span class="c-lb-thumb-live">LIVE</span>' : '';
    return `<button class="c-lb-thumb ${idx === lbIdx ? 'cur' : ''}" type="button" data-idx="${idx}">` +
      `<img loading="lazy" src="${esc(src)}" alt="">${live}${tag}</button>`;
  }).join('');
}

function _setLbGridOpen(open) {
  lbGridOpen = !!open;
  el('c-lb-grid-wrap')?.classList.toggle('hidden', !lbGridOpen);
  el('c-lb-grid-btn')?.classList.toggle('on', lbGridOpen);
  el('c-lb-bar')?.classList.toggle('hidden', lbGridOpen);
  if (lbGridOpen) _renderLbGrid();
}

function _bindLbOnce() {
  if (lbBound) return;
  lbBound = true;
  el('c-lb-close')?.addEventListener('click', closeChatLightbox);
  el('c-lb-prev')?.addEventListener('click', () => {
    if (lbIdx > 0) { lbIdx--; _renderLbCurrent(); }
  });
  el('c-lb-next')?.addEventListener('click', () => {
    if (lbIdx < lbItems.length - 1) { lbIdx++; _renderLbCurrent(); }
  });
  el('c-lb-zin')?.addEventListener('click', () => {
    lbZoom = Math.min(5, +(lbZoom + 0.25).toFixed(2));
    _applyLbTransform();
  });
  el('c-lb-zout')?.addEventListener('click', () => {
    lbZoom = Math.max(0.25, +(lbZoom - 0.25).toFixed(2));
    _applyLbTransform();
  });
  el('c-lb-reset')?.addEventListener('click', _resetLbTransform);
  el('c-lb-rot')?.addEventListener('click', () => {
    lbRot = (lbRot + 90) % 360;
    _applyLbTransform();
  });
  el('c-lb-grid-btn')?.addEventListener('click', () => _setLbGridOpen(!lbGridOpen));
  el('c-lb-live')?.addEventListener('click', _toggleLbLivePlay);
  el('c-lb-mute')?.addEventListener('click', () => {
    lbLiveMuted = !lbLiveMuted;
    const btn = el('c-lb-mute');
    if (btn) btn.textContent = lbLiveMuted ? '🔇 静音' : '🔊 有声';
    const v = el('c-lb-viewport')?.querySelector('video');
    if (v) v.muted = lbLiveMuted;
  });
  el('c-lb-speed')?.addEventListener('change', (ev) => {
    const v = el('c-lb-viewport')?.querySelector('video');
    if (v) v.playbackRate = Number(ev.target.value) || 1;
  });
  el('c-lb-grid')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.c-lb-thumb');
    if (!btn) return;
    lbIdx = Number(btn.dataset.idx) || 0;
    _setLbGridOpen(false);
    _renderLbCurrent();
  });

  // 滚轮缩放 + 拖拽平移 + 双击复位
  const vp = el('c-lb-viewport');
  let drag = null;
  vp?.addEventListener('wheel', (ev) => {
    if (!vp.querySelector('img')) return;
    ev.preventDefault();
    const delta = ev.deltaY < 0 ? 0.16 : -0.16;
    lbZoom = Math.max(0.25, Math.min(5, +(lbZoom + delta).toFixed(2)));
    _applyLbTransform();
  }, { passive: false });
  vp?.addEventListener('mousedown', (ev) => {
    if (!vp.querySelector('img') || ev.button !== 0) return;
    drag = { x: ev.clientX - lbPanX, y: ev.clientY - lbPanY };
    vp.classList.add('dragging');
  });
  vp?.addEventListener('mousemove', (ev) => {
    if (!drag) return;
    lbPanX = ev.clientX - drag.x;
    lbPanY = ev.clientY - drag.y;
    _applyLbTransform();
  });
  const endDrag = () => { drag = null; vp?.classList.remove('dragging'); };
  vp?.addEventListener('mouseup', endDrag);
  vp?.addEventListener('mouseleave', endDrag);
  vp?.addEventListener('dblclick', () => {
    if (vp.querySelector('img')) _resetLbTransform();
  });
}

async function openChatLightbox(opts = {}) {
  if (!currentChat) return;
  _bindLbOnce();
  const root = el('c-lb');
  if (!root) return;
  root.classList.remove('hidden');

  if (lbKeyHandler) document.removeEventListener('keydown', lbKeyHandler);
  lbKeyHandler = (ev) => {
    if (root.classList.contains('hidden')) return;
    if (ev.key === 'Escape') { ev.preventDefault(); closeChatLightbox(); }
    else if (ev.key === 'ArrowLeft' && !lbGridOpen && lbIdx > 0) {
      ev.preventDefault(); lbIdx--; _renderLbCurrent();
    } else if (ev.key === 'ArrowRight' && !lbGridOpen && lbIdx < lbItems.length - 1) {
      ev.preventDefault(); lbIdx++; _renderLbCurrent();
    } else if (ev.key === ' ' && !lbGridOpen && lbItems[lbIdx]?.live_src) {
      ev.preventDefault(); _toggleLbLivePlay();
    }
  };
  document.addEventListener('keydown', lbKeyHandler);

  // 先瞬时渲染点击的那张图，后台同步拉全会话媒体清单支持无缝左右翻页
  if (opts.directItem) {
    lbItems = [_buildLbUrls(opts.directItem)];
    lbIdx = 0;
    _setLbGridOpen(false);
    _renderLbCurrent();
  } else {
    lbItems = [];
    lbIdx = 0;
    _setLbGridOpen(!!opts.showGrid);
    el('c-lb-grid').innerHTML = '<div style="color:rgba(255,255,255,.65);padding:32px;text-align:center">正在加载会话媒体…</div>';
  }

  try {
    const d = await fetchJSON(
      `/api/chat/media-gallery?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(currentChat.username)}&limit=300`
    );
    if (gone() || root.classList.contains('hidden')) return;
    const list = (d.items || []).map(_buildLbUrls);
    if (list.length) {
      lbItems = list;
      if (opts.directItem) {
        const hit = lbItems.findIndex(x =>
          (opts.directItem.id && x.id === opts.directItem.id && x.ts === opts.directItem.ts) ||
          (opts.directItem.md5 && x.md5 === opts.directItem.md5)
        );
        lbIdx = hit >= 0 ? hit : 0;
        if (hit < 0) lbItems.unshift(_buildLbUrls(opts.directItem));
      } else {
        lbIdx = 0;
      }
      if (lbGridOpen) _renderLbGrid();
      else _renderLbCurrent();
    } else if (lbGridOpen) {
      _renderLbGrid();
    }
  } catch (e) {
    if (lbGridOpen) {
      el('c-lb-grid').innerHTML = `<div style="color:#ff8085;padding:32px;text-align:center">加载媒体列表失败：${esc(e.message)}</div>`;
    }
  }
}

function closeChatLightbox() {
  const root = el('c-lb');
  if (root) root.classList.add('hidden');
  const vp = el('c-lb-viewport');
  if (vp) vp.replaceChildren();
  if (lbKeyHandler) {
    document.removeEventListener('keydown', lbKeyHandler);
    lbKeyHandler = null;
  }
}

/* ── 全库跨会话搜索 / 群成员管理与导出 / 防撤回与联系人变动弹窗 ── */
async function loadGroupMembersForCurrent() {
  const s = currentChat;
  if (!s || !s.is_group) return;
  const d = await fetchJSON(
    `/api/chat/members?account=${encodeURIComponent(account)}&chat=${encodeURIComponent(s.username)}`
  );
  if (gone() || currentChat !== s) return;
  currentMembers = d.members || [];
  const sel = el('c-sender-select');
  if (sel) {
    const opts = ['<option value="">发言人：全部</option>'];
    for (const m of currentMembers) {
      const cnt = m.msg_count ? ` (${m.msg_count})` : '';
      const role = m.is_owner ? ' [群主]' : (m.is_admin ? ' [管理]' : '');
      opts.push(`<option value="${esc(m.username)}">${esc(m.display)}${role}${cnt}</option>`);
    }
    sel.innerHTML = opts.join('');
    if (filterSender) sel.value = filterSender;
  }
}

function renderMembersModalList() {
  const listEl = el('c-members-list');
  const q = (el('c-members-q')?.value || '').trim().toLowerCase();
  const filtered = currentMembers.filter(m => {
    if (!q) return true;
    const hay = `${m.display} ${m.group_nick} ${m.remark} ${m.nick_name} ${m.alias} ${m.username}`.toLowerCase();
    return hay.includes(q);
  });
  if (el('c-members-count')) {
    el('c-members-count').textContent = `共 ${filtered.length} / ${currentMembers.length} 人`;
  }
  if (!filtered.length) {
    listEl.innerHTML = '<div class="c-empty">没有匹配的群成员</div>';
    return;
  }
  listEl.innerHTML = filtered.map(m => {
    const roleCls = m.is_owner ? 'owner' : '';
    const roleBadge = m.role && m.role !== '成员'
      ? `<span class="c-mem-role ${roleCls}">${esc(m.role)}</span>` : '';
    const subParts = [];
    if (m.group_nick && m.group_nick !== m.display) subParts.push(`群昵称：${m.group_nick}`);
    if (m.nick_name && m.nick_name !== m.display) subParts.push(`昵称：${m.nick_name}`);
    if (m.alias) subParts.push(`微信号：${m.alias}`);
    subParts.push(m.username);
    return `<div class="c-mem-row">` +
      `<div class="c-mem-main"><div class="c-mem-name">${esc(m.display)}${roleBadge}</div>` +
      `<div class="c-mem-sub">${esc(subParts.join(' · '))}</div></div>` +
      `<span class="c-mem-cnt">${m.msg_count || 0} 条</span>` +
      `<button class="c-action" type="button" data-filter-sender="${esc(m.username)}">只看 TA</button>` +
      `</div>`;
  }).join('');
}

async function openMembersModal() {
  if (!currentChat || !currentChat.is_group) return;
  const modal = el('c-members-modal');
  modal.classList.remove('hidden');
  el('c-members-title').textContent = `群成员 · ${currentChat.display}`;
  el('c-members-q').value = '';
  el('c-members-list').innerHTML = '<div class="c-loading">正在读取群成员名单…</div>';
  if (!currentMembers.length) {
    await loadGroupMembersForCurrent();
  }
  if (!gone()) renderMembersModalList();
}

function downloadMembersExport(fmt) {
  if (!currentChat || !currentChat.is_group) return;
  const url = `/api/chat/members?account=${encodeURIComponent(account)}` +
    `&chat=${encodeURIComponent(currentChat.username)}&export=${encodeURIComponent(fmt)}`;
  const a = document.createElement('a');
  a.href = url;
  a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function openGlobalSearchModal() {
  const modal = el('c-gsearch-modal');
  if (!modal) return;
  modal.classList.remove('hidden');
  setTimeout(() => el('c-gsearch-q')?.focus(), 30);
}

function _highlightSnippetHtml(text, q) {
  const safe = esc(text || '');
  if (!q) return faceText(safe);
  const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
  return faceText(safe.replace(re, m => `<mark class="m-hit">${m}</mark>`));
}

function renderGlobalSearchResults() {
  const data = globalSearchCache;
  const chipsEl = el('c-gsearch-chips');
  const metaEl = el('c-gsearch-meta');
  const listEl = el('c-gsearch-list');
  if (!data) return;

  const byChat = data.by_chat || [];
  if (byChat.length > 1) {
    chipsEl.classList.remove('hidden');
    chipsEl.innerHTML =
      `<button class="chip ${!globalSearchChatFilter ? 'on' : ''}" data-gchat="">全部会话 (${data.total})</button>` +
      byChat.slice(0, 20).map(c =>
        `<button class="chip ${globalSearchChatFilter === c.chat ? 'on' : ''}" data-gchat="${esc(c.chat)}">${esc(c.display)} (${c.count})</button>`
      ).join('');
  } else {
    chipsEl.classList.add('hidden');
  }

  const rows = (data.results || []).filter(r => !globalSearchChatFilter || r.chat === globalSearchChatFilter);
  metaEl.textContent = `找到 ${data.total}${data.truncated ? '+' : ''} 条匹配，涉及 ${byChat.length} 个会话 · 点击任意结果直达原文`;
  if (!rows.length) {
    listEl.innerHTML = '<div class="c-empty">没有找到匹配的聊天记录</div>';
    return;
  }
  listEl.innerHTML = rows.map((r, idx) => {
    const senderPart = r.is_group && r.sender_name
      ? `<span class="c-gs-sender">${esc(r.sender_name)}</span>` : '';
    const vBadge = r.from_voice ? '<span class="c-mem-role">语音转文字</span>' : '';
    return `<button type="button" class="c-gs-item" data-gs-idx="${idx}" data-chat="${esc(r.chat)}" data-ts="${r.ts || 0}">` +
      `<div class="c-gs-head"><span class="c-gs-chat">${esc(r.chat_display)}</span>${senderPart}${vBadge}` +
      `<span class="c-gs-tm">${fmtTs(r.ts)}</span></div>` +
      `<div class="c-gs-text">${_highlightSnippetHtml(r.text, data.q)}</div>` +
      `</button>`;
  }).join('');
}

async function runGlobalSearch() {
  const q = (el('c-gsearch-q')?.value || '').trim();
  if (!q) { toast('请输入要搜索的关键词', true); return; }
  const kind = el('c-gsearch-kind')?.value || '';
  const incOff = el('c-gsearch-off')?.checked ? '1' : '0';
  el('c-gsearch-list').innerHTML = '<div class="c-loading">正在跨会话检索全库消息…</div>';
  el('c-gsearch-meta').textContent = '';
  globalSearchChatFilter = '';
  try {
    const d = await fetchJSON(
      `/api/chat/search?account=${encodeURIComponent(account)}&q=${encodeURIComponent(q)}` +
      (kind ? `&kind=${encodeURIComponent(kind)}` : '') +
      `&include_official=${incOff}&limit=150`
    );
    if (gone()) return;
    globalSearchCache = d;
    renderGlobalSearchResults();
  } catch (e) {
    if (!gone()) {
      el('c-gsearch-list').innerHTML = `<div class="c-empty">搜索失败：${esc(e.message)}</div>`;
    }
  }
}

let currentToolMode = 'revokes';
async function openToolModal(mode) {
  currentToolMode = mode;
  const modal = el('c-tool-modal');
  const titleEl = el('c-tool-title');
  const bodyEl = el('c-tool-body');
  if (!modal) return;
  modal.classList.remove('hidden');
  titleEl.textContent = mode === 'revokes' ? '↩️ 本地防撤回留痕记录' : '📋 联系人与群聊变动时间轴';
  bodyEl.innerHTML = '<div class="c-loading">正在加载记录…</div>';
  try {
    if (mode === 'revokes') {
      const d = await fetchJSON(`/api/chat/revokes?account=${encodeURIComponent(account)}&limit=100`);
      if (gone()) return;
      const items = d.items || [];
      if (!items.length) {
        bodyEl.innerHTML = '<div class="c-empty">暂无已捕获的撤回原消息<br><span class="c-empty-sub">只要保持「微信记忆」实时同步开启，今后收到的消息被对方撤回时将自动在此留存原内容（纯本地只读，零封号风险）</span></div>';
        return;
      }
      bodyEl.innerHTML = `<div class="c-gsearch-meta">共留存 ${items.length} 条撤回原消息 · 点击可跳回对应会话</div>` +
        `<div class="c-gsearch-list">` +
        items.map(it =>
          `<button type="button" class="c-gs-item" data-jump-chat="${esc(it.chat)}" data-jump-ts="${it.ts || 0}">` +
          `<div class="c-gs-head"><span class="c-gs-chat">${esc(it.chat_display || it.chat)}</span>` +
          (it.sender_name ? `<span class="c-gs-sender">${esc(it.sender_name)}</span>` : '') +
          `<span class="c-gs-tm">${fmtTs(it.ts)}</span></div>` +
          `<div class="c-gs-text">${faceText(esc(it.orig_text || '[媒体消息]'))}</div>` +
          `</button>`
        ).join('') + `</div>`;
    } else {
      const d = await fetchJSON(`/api/chat/contact-events?account=${encodeURIComponent(account)}&limit=120`);
      if (gone()) return;
      const items = d.items || [];
      const sum = d.baseline_count ? `已建立 ${d.baseline_count} 位联系人/群聊基线快照` : '已开启变动追踪';
      if (!items.length) {
        bodyEl.innerHTML = `<div class="c-empty">暂未检测到新的联系人或群聊变动<br><span class="c-empty-sub">${esc(sum)} · 今后新加好友、改备注或群聊增减都会自动记录在这里</span></div>`;
        return;
      }
      const kindMap = {
        added: '✨ 新增好友',
        removed: '👋 移除/退群',
        remark_changed: '✏️ 备注变更',
        nick_changed: '🏷️ 昵称变更',
        room_added: '👥 新加入群聊',
        room_members_changed: '👥 群成员变动',
      };
      bodyEl.innerHTML = `<div class="c-gsearch-meta">${esc(sum)} · 共记录 ${items.length} 条变动</div>` +
        `<div class="c-gsearch-list">` +
        items.map(it =>
          `<div class="c-gs-item">` +
          `<div class="c-gs-head"><span class="c-mem-role">${esc(kindMap[it.kind] || it.kind)}</span>` +
          `<span class="c-gs-chat">${esc(it.display || it.username)}</span>` +
          `<span class="c-gs-tm">${fmtTs(it.ts)}</span></div>` +
          `<div class="c-gs-text">${esc(it.detail || '')}</div>` +
          `</div>`
        ).join('') + `</div>`;
    }
  } catch (e) {
    if (!gone()) bodyEl.innerHTML = `<div class="c-empty">加载失败：${esc(e.message)}</div>`;
  }
}

async function jumpToChatAndTs(chatUsername, ts, displayFallback) {
  el('c-gsearch-modal')?.classList.add('hidden');
  el('c-tool-modal')?.classList.add('hidden');
  el('c-alerts-modal')?.classList.add('hidden');
  hideAlertBanner();
  let target = sessions.find(s => s.username === chatUsername);
  if (!target) {
    target = { username: chatUsername, display: displayFallback || chatUsername, is_group: chatUsername.endsWith('@chatroom') };
  }
  if (!currentChat || currentChat.username !== target.username) {
    await openChat(target);
  }
  if (ts > 0 && !gone()) {
    await jumpToTs(ts, '');
  }
}

function bindExtraModals() {
  // 全库搜索
  el('c-gsearch-close')?.addEventListener('click', () => el('c-gsearch-modal')?.classList.add('hidden'));
  el('c-gsearch-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('c-gsearch-modal')) el('c-gsearch-modal').classList.add('hidden');
  });
  el('c-gsearch-go')?.addEventListener('click', runGlobalSearch);
  el('c-gsearch-q')?.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') { ev.preventDefault(); runGlobalSearch(); }
    if (ev.key === 'Escape') el('c-gsearch-modal')?.classList.add('hidden');
  });
  el('c-gsearch-chips')?.addEventListener('click', (ev) => {
    const c = ev.target.closest('[data-gchat]');
    if (!c) return;
    globalSearchChatFilter = c.dataset.gchat || '';
    renderGlobalSearchResults();
  });
  el('c-gsearch-list')?.addEventListener('click', (ev) => {
    const row = ev.target.closest('.c-gs-item[data-chat]');
    if (!row) return;
    jumpToChatAndTs(row.dataset.chat, Number(row.dataset.ts) || 0).catch(() => {});
  });

  // 群成员弹窗
  el('c-members-close')?.addEventListener('click', () => el('c-members-modal')?.classList.add('hidden'));
  el('c-members-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('c-members-modal')) el('c-members-modal').classList.add('hidden');
  });
  el('c-members-q')?.addEventListener('input', renderMembersModalList);
  el('c-members-exp-xlsx')?.addEventListener('click', () => downloadMembersExport('xlsx'));
  el('c-members-exp-csv')?.addEventListener('click', () => downloadMembersExport('csv'));
  el('c-members-exp-json')?.addEventListener('click', () => downloadMembersExport('json'));
  el('c-members-list')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-filter-sender]');
    if (!btn) return;
    const su = btn.dataset.filterSender;
    el('c-members-modal')?.classList.add('hidden');
    filterSender = su;
    if (el('c-sender-select')) el('c-sender-select').value = su;
    filterActive = true;
    runFilteredLoad();
  });

  // 防撤回 & 变动弹窗
  el('c-tool-close')?.addEventListener('click', () => el('c-tool-modal')?.classList.add('hidden'));
  el('c-tool-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('c-tool-modal')) el('c-tool-modal').classList.add('hidden');
  });
  el('c-tool-refresh')?.addEventListener('click', () => openToolModal(currentToolMode));
  el('c-tool-body')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-jump-chat]');
    if (!btn) return;
    jumpToChatAndTs(btn.dataset.jumpChat, Number(btn.dataset.jumpTs) || 0).catch(() => {});
  });

  // 合并转发独立阅读弹窗
  el('c-record-close')?.addEventListener('click', () => el('c-record-modal')?.classList.add('hidden'));
  el('c-record-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('c-record-modal')) el('c-record-modal').classList.add('hidden');
  });
  el('c-record-wx-btn')?.addEventListener('click', activateWeChatWindow);
  el('c-record-body')?.addEventListener('click', (ev) => {
    if (handleVideoCardClick(ev)) return;
    const img = ev.target.closest('.m-record-img');
    if (!img) return;
    const baseSrc = img.src;
    const hqSrc = baseSrc.includes('/media/rec/image')
      ? baseSrc.replace(/([?&])thumb=1(&|$)/, '$1thumb=0$2')
      : (baseSrc.includes('hq=1') ? baseSrc : (baseSrc + (baseSrc.includes('?') ? '&' : '?') + 'hq=1'));
    openChatLightbox({
      directItem: {
        kind: 'image',
        id: 0,
        ts: 0,
        sender: '',
        md5: img.dataset.md5 || '',
        bubble_md5: '',
        src: baseSrc,
        hqSrc,
        downloadSrc: hqSrc + (hqSrc.includes('?') ? '&' : '?') + 'download=1',
      },
    });
  });
  el('c-record-body')?.addEventListener('error', (ev) => {
    const img = ev.target;
    if (!img || img.tagName !== 'IMG') return;
    if (img.dataset.videoPoster !== undefined) {
      img.classList.add('m-video-noposter');
    } else if (img.dataset.fallbackSrc && img.dataset.fallbackUsed !== '1') {
      img.dataset.fallbackUsed = '1';
      img.src = img.dataset.fallbackSrc;
    }
  }, true);

  // 实时提醒中心弹窗 & 页内浮卡
  el('c-alerts-close')?.addEventListener('click', () => el('c-alerts-modal')?.classList.add('hidden'));
  el('c-alerts-modal')?.addEventListener('click', (ev) => {
    if (ev.target === el('c-alerts-modal')) el('c-alerts-modal').classList.add('hidden');
  });
  el('c-alerts-test-btn')?.addEventListener('click', triggerTestAlert);
  el('c-alerts-wx-btn')?.addEventListener('click', activateWeChatWindow);
  el('c-al-enabled')?.addEventListener('change', onAlertMasterToggle);
  el('c-al-kw-on')?.addEventListener('change', () => {
    el('c-al-kw-wrap')?.classList.toggle('hidden', !el('c-al-kw-on')?.checked);
  });
  el('c-al-scope')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-scope]');
    if (!btn) return;
    setAlertScope(btn.dataset.scope || 'all');
  });
  el('c-al-wl-q')?.addEventListener('input', () => renderAlertChatPicker('whitelist'));
  el('c-al-ig-q')?.addEventListener('input', () => renderAlertChatPicker('ignore'));
  el('c-al-wl-list')?.addEventListener('change', (ev) => {
    const cb = ev.target.closest('input[data-al-chat]');
    if (!cb) return;
    if (cb.checked) alertsWhitelist.add(cb.dataset.alChat);
    else alertsWhitelist.delete(cb.dataset.alChat);
    updateAlertPickerCounts();
  });
  el('c-al-ig-list')?.addEventListener('change', (ev) => {
    const cb = ev.target.closest('input[data-al-chat]');
    if (!cb) return;
    if (cb.checked) alertsIgnore.add(cb.dataset.alChat);
    else alertsIgnore.delete(cb.dataset.alChat);
    updateAlertPickerCounts();
  });
  el('c-al-save')?.addEventListener('click', () => saveAlertsFromForm(false));
  el('c-al-tab-rules')?.addEventListener('click', () => switchAlertsTab('rules'));
  el('c-al-tab-events')?.addEventListener('click', () => switchAlertsTab('events'));
  el('c-al-events-refresh')?.addEventListener('click', () => loadAlertEvents());
  el('c-al-events-clear')?.addEventListener('click', clearAlertEvents);
  el('c-al-events-list')?.addEventListener('click', (ev) => {
    const wxBtn = ev.target.closest('[data-al-wx]');
    if (wxBtn) { activateWeChatWindow(); return; }
    const jpBtn = ev.target.closest('[data-jump-chat]');
    if (jpBtn) {
      jumpToChatAndTs(jpBtn.dataset.jumpChat, Number(jpBtn.dataset.jumpTs) || 0).catch(() => {});
    }
  });
  el('c-ab-close')?.addEventListener('click', hideAlertBanner);
  el('c-ab-wx')?.addEventListener('click', () => {
    activateWeChatWindow();
    hideAlertBanner();
  });
  el('c-ab-jump')?.addEventListener('click', () => {
    const ev = alertBannerEvent;
    hideAlertBanner();
    if (ev && ev.chat) {
      jumpToChatAndTs(ev.chat, Number(ev.ts) || 0).catch(() => {});
    }
  });
  el('c-alert-banner')?.addEventListener('mouseenter', () => {
    if (alertBannerTimer) { clearTimeout(alertBannerTimer); alertBannerTimer = null; }
  });
  el('c-alert-banner')?.addEventListener('mouseleave', () => {
    if (alertBannerEvent && !el('c-alert-banner')?.classList.contains('hidden')) {
      alertBannerTimer = setTimeout(hideAlertBanner, 4500);
    }
  });

  // 快捷键 ⌘⇧F / Ctrl+Shift+F 打开全库全文搜索
  if (globalSearchKeyHandler) document.removeEventListener('keydown', globalSearchKeyHandler);
  globalSearchKeyHandler = (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.shiftKey && ev.key.toLowerCase() === 'f') {
      ev.preventDefault();
      openGlobalSearchModal();
    }
  };
  document.addEventListener('keydown', globalSearchKeyHandler);
}

/* ── 实时提醒中心（红包极速强提醒 + 免打扰群关键词哨兵） ── */

function updateAlertIndicator(cfg, fastLive) {
  if (gone()) return;
  const on = !!(cfg && cfg.enabled);
  const btn = el('c-alerts-btn');
  if (btn) {
    btn.classList.toggle('active', on);
    btn.title = on
      ? (cfg.fast_mode ? '实时提醒已开启（极速模式 ~1 秒送达）' : '实时提醒已开启（常规省电模式）')
      : '红包极速提醒与免打扰群关键词哨兵（点击配置）';
  }
  const badge = el('c-alerts-badge');
  if (badge) {
    badge.classList.toggle('on', on);
    if (!on) badge.textContent = '未开启';
    else badge.textContent = (fastLive ?? cfg.fast_mode) ? '极速监听中 ~1s' : '常规监听中';
  }
  const master = document.querySelector('.c-al-master');
  if (master) master.classList.toggle('on', on);
}

async function loadAlertsConfig(silent = false) {
  const data = await fetchJSON('/api/alerts/config');
  if (gone() || !data) return null;
  alertsConfig = data.config || {};
  if (typeof data.alert_rev === 'number' && liveLastAlertRev < 0) {
    liveLastAlertRev = data.alert_rev;
  }
  updateAlertIndicator(alertsConfig, data.live_sync_fast_mode);
  if (!silent) applyAlertsConfigToForm(alertsConfig);
  return data;
}

function setAlertScope(scope) {
  alertsScope = (scope === 'groups' || scope === 'whitelist') ? scope : 'all';
  document.querySelectorAll('#c-al-scope [data-scope]').forEach((b) => {
    b.classList.toggle('on', b.dataset.scope === alertsScope);
  });
  el('c-al-whitelist-box')?.classList.toggle('hidden', alertsScope !== 'whitelist');
  if (alertsScope === 'whitelist') {
    renderAlertChatPicker('whitelist');
  }
}

function updateAlertPickerCounts() {
  const wlCnt = el('c-al-wl-cnt');
  if (wlCnt) wlCnt.textContent = `已选 ${alertsWhitelist.size} 个`;
  const igCnt = el('c-al-ig-cnt');
  if (igCnt) igCnt.textContent = `已屏蔽 ${alertsIgnore.size} 个`;
}

function renderAlertChatPicker(mode) {
  const isWl = mode === 'whitelist';
  const listEl = el(isWl ? 'c-al-wl-list' : 'c-al-ig-list');
  const qEl = el(isWl ? 'c-al-wl-q' : 'c-al-ig-q');
  if (!listEl) return;
  const kw = (qEl ? qEl.value : '').trim().toLowerCase();
  const chosen = isWl ? alertsWhitelist : alertsIgnore;
  const pool = (sessions || []).filter((s) => {
    if (!s || !s.username || s.is_official || s.is_folded) return false;
    if (!kw) return true;
    return (s.display || '').toLowerCase().includes(kw) || s.username.toLowerCase().includes(kw);
  });
  // 已勾选的与群聊优先排前面，方便快速选择免打扰群
  const sorted = [...pool].sort((a, b) => {
    const ca = chosen.has(a.username) ? 1 : 0;
    const cb = chosen.has(b.username) ? 1 : 0;
    if (ca !== cb) return cb - ca;
    const ga = a.is_group ? 1 : 0;
    const gb = b.is_group ? 1 : 0;
    if (ga !== gb) return gb - ga;
    return (b.last_time || 0) - (a.last_time || 0);
  }).slice(0, 120);

  if (!sorted.length) {
    listEl.innerHTML = '<div class="c-empty">未找到匹配的群聊或联系人</div>';
    return;
  }
  listEl.innerHTML = sorted.map((s) => {
    const chk = chosen.has(s.username) ? 'checked' : '';
    const prefix = s.is_group ? '👥 ' : '';
    return `<label class="c-al-pick-item" title="${esc(s.display || s.username)}">` +
      `<input type="checkbox" data-al-chat="${esc(s.username)}" ${chk}>` +
      `<span>${prefix}${esc(s.display || s.username)}</span>` +
      `</label>`;
  }).join('');
  updateAlertPickerCounts();
}

function applyAlertsConfigToForm(cfg) {
  if (gone() || !cfg) return;
  if (el('c-al-enabled')) el('c-al-enabled').checked = !!cfg.enabled;
  if (el('c-al-rp')) el('c-al-rp').checked = cfg.red_packet_enabled !== false;
  if (el('c-al-fast')) el('c-al-fast').checked = cfg.fast_mode !== false;
  if (el('c-al-kw-on')) el('c-al-kw-on').checked = !!cfg.keyword_enabled;
  if (el('c-al-keywords')) el('c-al-keywords').value = (cfg.keywords || []).join(', ');
  el('c-al-kw-wrap')?.classList.toggle('hidden', !cfg.keyword_enabled);
  if (el('c-al-sound')) el('c-al-sound').checked = cfg.sound_enabled !== false;
  if (el('c-al-sysnotify')) el('c-al-sysnotify').checked = cfg.system_notify !== false;
  if (el('c-al-ignore-self')) el('c-al-ignore-self').checked = cfg.ignore_self !== false;
  if (el('c-al-auto-wx')) el('c-al-auto-wx').checked = !!cfg.auto_activate_wechat;
  alertsWhitelist = new Set(cfg.whitelist_chats || []);
  alertsIgnore = new Set(cfg.ignore_chats || []);
  setAlertScope(cfg.scope || 'all');
  renderAlertChatPicker('ignore');
  updateAlertPickerCounts();
}

function collectAlertsFormPayload() {
  const rawKw = el('c-al-keywords') ? el('c-al-keywords').value : '';
  const keywords = rawKw.split(/[,，;\n]+/).map(s => s.trim()).filter(Boolean);
  return {
    enabled: !!el('c-al-enabled')?.checked,
    red_packet_enabled: !!el('c-al-rp')?.checked,
    fast_mode: !!el('c-al-fast')?.checked,
    keyword_enabled: !!el('c-al-kw-on')?.checked,
    keywords,
    sound_enabled: !!el('c-al-sound')?.checked,
    system_notify: !!el('c-al-sysnotify')?.checked,
    ignore_self: !!el('c-al-ignore-self')?.checked,
    auto_activate_wechat: !!el('c-al-auto-wx')?.checked,
    scope: alertsScope,
    whitelist_chats: [...alertsWhitelist],
    ignore_chats: [...alertsIgnore],
  };
}

async function saveAlertsFromForm(fromMasterToggle) {
  const payload = collectAlertsFormPayload();
  if (payload.enabled && !payload.red_packet_enabled && (!payload.keyword_enabled || !payload.keywords.length)) {
    if (!fromMasterToggle) {
      toast('请至少开启红包提醒，或填写至少一个关键词', true);
      return;
    }
    payload.red_packet_enabled = true;
    if (el('c-al-rp')) el('c-al-rp').checked = true;
  }
  const btn = el('c-al-save');
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/alerts/config', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data) throw new Error((data && data.error) || '保存失败');
    alertsConfig = data.config || payload;
    updateAlertIndicator(alertsConfig, data.live_sync_fast_mode);
    // 顺手拉取一次实时同步状态，更新顶栏「极速 / 实时」胶囊
    pollLiveSync(false).catch(() => {});
    if (fromMasterToggle) {
      toast(alertsConfig.enabled
        ? (alertsConfig.fast_mode ? '已开启实时提醒（极速监听中）' : '已开启实时提醒')
        : '已关闭实时提醒，同步节拍已恢复省电模式');
    } else {
      toast('提醒规则已保存并即时生效');
    }
  } catch (e) {
    toast('保存提醒设置失败：' + (e.message || e), true);
  } finally {
    if (!gone() && btn) btn.disabled = false;
  }
}

function onAlertMasterToggle() {
  saveAlertsFromForm(true);
}

function switchAlertsTab(tab) {
  alertsTab = tab === 'events' ? 'events' : 'rules';
  el('c-al-tab-rules')?.classList.toggle('on', alertsTab === 'rules');
  el('c-al-tab-events')?.classList.toggle('on', alertsTab === 'events');
  el('c-al-tab-rules')?.setAttribute('aria-selected', alertsTab === 'rules' ? 'true' : 'false');
  el('c-al-tab-events')?.setAttribute('aria-selected', alertsTab === 'events' ? 'true' : 'false');
  el('c-al-pane-rules')?.classList.toggle('hidden', alertsTab !== 'rules');
  el('c-al-pane-events')?.classList.toggle('hidden', alertsTab !== 'events');
  if (alertsTab === 'events') {
    loadAlertEvents();
  }
}

async function openAlertsModal() {
  if (!account) return;
  el('c-alerts-modal')?.classList.remove('hidden');
  switchAlertsTab('rules');
  try {
    await loadAlertsConfig(false);
    await loadAlertEvents(true);
  } catch (e) {
    toast('加载提醒设置失败：' + (e.message || e), true);
  }
}

async function loadAlertEvents(onlyCount = false) {
  if (!account) return null;
  const listEl = el('c-al-events-list');
  if (!onlyCount && listEl) {
    listEl.innerHTML = '<div class="c-loading">加载捕获记录…</div>';
  }
  try {
    const data = await fetchJSON(`/api/alerts/events?account=${encodeURIComponent(account)}&limit=80`);
    if (gone() || !data) return null;
    const rpCnt = Number(data.today_red_packets || 0);
    const kwCnt = Number(data.today_keywords || 0);
    const totalToday = rpCnt + kwCnt;
    const pill = el('c-al-today-pill');
    if (pill) {
      pill.textContent = String(totalToday);
      pill.classList.toggle('hidden', totalToday <= 0);
    }
    const sumEl = el('c-al-events-summary');
    if (sumEl) {
      sumEl.textContent = `今日捕获：红包 ${rpCnt} 个 · 关键词 ${kwCnt} 条`;
    }
    if (onlyCount || !listEl) return data;
    const items = data.items || [];
    if (!items.length) {
      listEl.innerHTML = '<div class="c-empty">暂无提醒记录，开启提醒后新捕获的红包与关键词会实时出现在这里</div>';
      return data;
    }
    listEl.innerHTML = items.map((ev) => {
      const isRp = ev.kind === 'red_packet';
      const cls = isRp ? 'rp' : 'kw';
      const tag = isRp ? '🧧 红包' : `🔑 ${ev.matched_keyword || '关键词'}`;
      return `<div class="c-al-ev-item ${cls}">` +
        `<div class="c-al-ev-main">` +
        `<div class="c-al-ev-head">` +
        `<span class="c-al-tag ${cls}">${esc(tag)}</span>` +
        `<span class="c-al-ev-chat">${esc(ev.chat_display || ev.chat)}</span>` +
        `<span class="c-al-ev-tm">${esc(fmtTs(ev.ts || ev.captured_at))}</span>` +
        `</div>` +
        `<div class="c-al-ev-text">${esc(ev.body || ev.title)}</div>` +
        `</div>` +
        `<div class="c-al-ev-ops">` +
        `<button class="c-action" type="button" data-al-wx="1">切微信</button>` +
        `<button class="c-action" type="button" data-jump-chat="${esc(ev.chat)}" data-jump-ts="${ev.ts || 0}">看原文</button>` +
        `</div>` +
        `</div>`;
    }).join('');
    return data;
  } catch (e) {
    if (!onlyCount && listEl && !gone()) {
      listEl.innerHTML = `<div class="c-empty">加载失败：${esc(e.message)}</div>`;
    }
    return null;
  }
}

async function clearAlertEvents() {
  if (!account) return;
  try {
    const r = await fetch(`/api/alerts/events?account=${encodeURIComponent(account)}`, { method: 'DELETE' });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || '清空失败');
    toast(`已清空 ${data.deleted || 0} 条提醒记录`);
    await loadAlertEvents();
  } catch (e) {
    toast('清空记录失败：' + (e.message || e), true);
  }
}

async function triggerTestAlert() {
  const btn = el('c-alerts-test-btn');
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/alerts/test', { method: 'POST' });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || '发送失败');
    toast(data.message || '已发送测试红包通知');
    showAlertBanner({
      kind: 'red_packet',
      title: '红包提醒 · 测试群聊',
      body: '群友发了一个红包：恭喜发财，大吉大利（测试提醒）',
      chat: currentChat ? currentChat.username : '',
      ts: 0,
    });
  } catch (e) {
    toast('测试提醒失败：' + (e.message || e), true);
  } finally {
    if (!gone() && btn) btn.disabled = false;
  }
}

async function activateWeChatWindow() {
  try {
    const r = await fetch('/api/alerts/activate-wechat', { method: 'POST' });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      toast((data && (data.message || data.error)) || '未能切到微信窗口', true);
      return;
    }
    toast(data.message || '已将微信切到前台');
  } catch (e) {
    toast('切回微信失败：' + (e.message || e), true);
  }
}

function showAlertBanner(ev) {
  if (gone() || !ev) return;
  const box = el('c-alert-banner');
  if (!box) return;
  alertBannerEvent = ev;
  const isRp = ev.kind === 'red_packet';
  box.classList.remove('hidden', 'rp', 'kw');
  box.classList.add(isRp ? 'rp' : 'kw');
  if (el('c-ab-ico')) el('c-ab-ico').textContent = isRp ? '🧧' : '🔑';
  if (el('c-ab-title')) el('c-ab-title').textContent = ev.title || (isRp ? '红包提醒' : '关键词提醒');
  if (el('c-ab-body')) el('c-ab-body').textContent = ev.body || '';
  const jp = el('c-ab-jump');
  if (jp) jp.classList.toggle('hidden', !ev.chat);
  if (alertBannerTimer) clearTimeout(alertBannerTimer);
  alertBannerTimer = setTimeout(hideAlertBanner, 9000);
}

function hideAlertBanner() {
  if (alertBannerTimer) { clearTimeout(alertBannerTimer); alertBannerTimer = null; }
  alertBannerEvent = null;
  el('c-alert-banner')?.classList.add('hidden');
}

async function onNewAlertCaptured() {
  if (gone() || !account) return;
  try {
    const modalOpen = !el('c-alerts-modal')?.classList.contains('hidden');
    const data = await loadAlertEvents(!(modalOpen && alertsTab === 'events'));
    if (gone() || !data || !data.items || !data.items.length) return;
    showAlertBanner(data.items[0]);
  } catch (e) { /* 静默忽略 */ }
}

export function destroy() {
  closeChatLightbox();
  stopLiveSync();
  stopBottomFollow();
  closeMenu();
  hideAlertBanner();
  if (globalSearchKeyHandler) {
    document.removeEventListener('keydown', globalSearchKeyHandler);
    globalSearchKeyHandler = null;
  }
  if (statsModalKeyHandler) {
    document.removeEventListener('keydown', statsModalKeyHandler);
    statsModalKeyHandler = null;
  }
  lbBound = false;
}
export { init };
