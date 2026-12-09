/* 微信通讯录与「曾经的好友」找回页面 */
const { esc, fetchJSON, copyText, toast, getAccount, go, fmtTs } = window.SX;

const TAB_INFO = {
  friends: { title: '好友', desc: '当前通讯录中的微信好友与企业微信联系人（按最近聊天排序）' },
  groups: { title: '群聊', desc: '本地通讯录中的所有微信群聊（附成员人数与历史消息数）' },
  official: { title: '公众号', desc: '本地通讯录中的订阅号 / 公众号' },
  service: { title: '服务号', desc: '本地通讯录中的微信服务号' },
  former: { title: '曾经的好友', desc: '已不在好友列表的历史好友（自动区分「我删除了对方」与「对方曾删过我」，附微信号与共同群聊找回线索）' },
  peer_removed: { title: '被删 / 拒收（对方删我）', desc: '基于本地私聊系统提示精准识别曾触发「开启了朋友验证」或「被对方拒收」的联系人，按是否仍被删与时间排序' },
  blacklist: { title: '黑名单', desc: '本地通讯录中标记为黑名单的联系人' },
  changes: { title: '好友变动记录', desc: '软件运行期间后台只读留痕捕获的新增好友、移除好友、近期被删/拒收、改备注与群成员变动记录' },
};

const CHANGE_LABELS = {
  added: '➕ 新增好友',
  friend_added: '➕ 新增好友',
  removed: '🗑 移出通讯录',
  friend_removed: '🗑 移出通讯录',
  peer_deleted_me: '⚠️ 对方疑似删了我',
  peer_blocked_me: '🚫 消息被对方拒收',
  remark_changed: '✏️ 修改备注',
  nick_changed: '🏷 昵称变更',
  room_members_changed: '👥 群成员变动',
};

let account = null;
let curTab = 'friends';
let searchTimer = null;

function el(id) { return document.getElementById(id); }
function gone() { return !document.getElementById('ct-page'); }

function avaUrl(un) {
  return `/api/chat/avatar?account=${encodeURIComponent(account || '')}&username=${encodeURIComponent(un || '')}`;
}

function updateTabUI() {
  document.querySelectorAll('#ct-tabs .ct-cat').forEach(btn => {
    const active = btn.dataset.tab === curTab;
    btn.classList.toggle('on', active);
    btn.setAttribute('aria-selected', String(active));
  });
  el('ct-btn-changes')?.classList.toggle('on', curTab === 'changes');
  const info = TAB_INFO[curTab] || TAB_INFO.friends;
  if (el('ct-title')) el('ct-title').textContent = info.title;
  if (el('ct-sub')) el('ct-sub').textContent = info.desc;
  el('ct-former-tip')?.classList.toggle('hidden', curTab !== 'former');
  el('ct-peer-tip')?.classList.toggle('hidden', curTab !== 'peer_removed');
  document.querySelectorAll('.ct-exp-btn').forEach(b => {
    b.disabled = (curTab === 'changes');
  });
}

function updateCounts(counts, changesCount) {
  if (!counts) return;
  for (const k of ['friends', 'groups', 'official', 'service', 'former', 'peer_removed', 'blacklist']) {
    const node = el(`ct-cnt-${k}`);
    if (node) node.textContent = String(counts[k] || 0);
  }
  const chNode = el('ct-cnt-changes');
  if (chNode && typeof changesCount === 'number') chNode.textContent = String(changesCount);
}

function renderCard(it) {
  const disp = it.display || it.username || '';
  const initial = disp.trim().slice(0, 1) || '?';
  const avaImg = it.has_avatar
    ? `<img src="${esc(avaUrl(it.username))}" alt="" loading="lazy" onerror="this.remove()">`
    : '';

  const subNick = (it.remark && it.nick_name && it.remark !== it.nick_name)
    ? `<span class="ct-subname">昵称：${esc(it.nick_name)}</span>`
    : '';

  let pillCls = 'ct-pill';
  if (it.category === 'friends') pillCls += ' ct-pill--friend';
  else if (it.category === 'former') pillCls += ' ct-pill--former';
  else if (it.category === 'blacklist') pillCls += ' ct-pill--black';
  else if (it.category === 'peer_removed') {
    pillCls += (it.anomaly && it.anomaly.recovered) ? ' ct-pill--recovered' : ' ct-pill--black';
  }

  // 删除方向徽章（在「曾经的好友」和「好友」卡片上直观区隔「我删对方」vs「对方曾删我」）
  let dirPill = '';
  if (it.category !== 'peer_removed' && it.delete_direction_label) {
    let dCls = 'ct-pill ct-pill--self-del';
    let icon = '✂️ ';
    if (it.delete_direction === 'peer_deleted_me' || it.delete_direction === 'peer_blocked_me') {
      dCls = 'ct-pill ct-pill--black';
      icon = '⚠️ ';
    } else if (it.delete_direction === 'peer_removed_recovered') {
      dCls = 'ct-pill ct-pill--recovered';
      icon = '✓ ';
    } else if (it.delete_direction === 'i_blocked_peer') {
      dCls = 'ct-pill ct-pill--black';
      icon = '🚫 ';
    }
    dirPill = `<span class="${dCls}">${icon}${esc(it.delete_direction_label)}</span>`;
  }

  const aliasHtml = it.alias
    ? `<span>微信号：<code class="ct-alias">${esc(it.alias)}</code></span>`
    : '';
  const wxidHtml = it.username
    ? `<span class="ct-wxid" title="微信原始账号 ID">${esc(it.username)}</span>`
    : '';

  const tags = [];
  if (it.category === 'groups' && it.member_count) {
    tags.push(`<span class="ct-tag">👥 ${it.member_count} 位成员</span>`);
  }
  if (it.category === 'former' || it.category === 'blacklist' || it.category === 'peer_removed') {
    for (const r of (it.reasons || [])) {
      tags.push(`<span class="ct-tag">${esc(r)}</span>`);
    }
    if (it.dm_last_text) {
      tags.push(`<span class="ct-tag">🕒 最近聊天：${esc(it.dm_last_text)}</span>`);
    }
  } else {
    if (it.dm_count > 0) {
      tags.push(`<span class="ct-tag">💬 ${it.dm_count} 条消息${it.dm_last_text ? ` · ${esc(it.dm_last_text)}` : ''}</span>`);
    } else if (it.dm_last_text) {
      tags.push(`<span class="ct-tag">🕒 最近聊天：${esc(it.dm_last_text)}</span>`);
    }
    if (it.sns_count > 0) {
      tags.push(`<span class="ct-tag">📷 ${it.sns_count} 条朋友圈</span>`);
    }
  }
  if (it.description) {
    tags.push(`<span class="ct-tag">📝 ${esc(it.description)}</span>`);
  }

  const cgroups = it.common_groups || [];
  const groupsHtml = cgroups.length
    ? `<div class="ct-groups-row"><span>👥 共同群聊（可进群点头像加回）：</span>` +
      cgroups.map(g =>
        `<button type="button" class="ct-group-chip" data-jump-chat="${esc(g.chat)}" data-jump-name="${esc(g.name || g.chat)}" title="打开共同群聊">${esc(g.name || g.chat)}</button>`
      ).join('') +
      `</div>`
    : '';

  const copyVal = it.alias || it.username || '';
  const copyLabel = it.alias ? '复制微信号' : '复制 ID';
  const showChatBtn = it.has_chat || it.dm_count > 0 || it.category === 'friends' || it.category === 'groups';
  const showSnsBtn = it.sns_count > 0;
  const anomalyTs = (it.anomaly && it.anomaly.event_ts) ? Number(it.anomaly.event_ts) : 0;

  return `<article class="ct-card">` +
    `<span class="ct-ava"><span>${esc(initial)}</span>${avaImg}</span>` +
    `<div class="ct-body">` +
      `<div class="ct-name-row">` +
        `<span class="ct-name">${esc(disp)}</span>` +
        subNick +
        `<span class="${pillCls}">${esc(it.category_label || '')}</span>` +
        dirPill +
      `</div>` +
      ((aliasHtml || wxidHtml) ? `<div class="ct-id-row">${aliasHtml}${wxidHtml}</div>` : '') +
      (tags.length ? `<div class="ct-tags">${tags.join('')}</div>` : '') +
      groupsHtml +
    `</div>` +
    `<div class="ct-ops">` +
      `<div class="ct-op-row">` +
        (anomalyTs ? `<button type="button" class="ct-op-btn primary" data-jump-chat="${esc(it.username)}" data-jump-name="${esc(disp)}" data-jump-ts="${anomalyTs}" title="直接定位到触发朋友验证/拒收的那条记录">定位当时现场</button>` : '') +
        (copyVal ? `<button type="button" class="ct-op-btn${(!anomalyTs && it.category === 'former') ? ' primary' : ''}" data-copy="${esc(copyVal)}" data-copy-lbl="${esc(copyLabel)}">${copyLabel}</button>` : '') +
        (showChatBtn && !anomalyTs ? `<button type="button" class="ct-op-btn" data-jump-chat="${esc(it.username)}" data-jump-name="${esc(disp)}">看聊天</button>` : '') +
        (showSnsBtn ? `<button type="button" class="ct-op-btn" data-jump-sns="${esc(it.username)}">看朋友圈</button>` : '') +
      `</div>` +
    `</div>` +
  `</article>`;
}

async function loadChanges() {
  if (gone() || !account) return;
  el('ct-list').innerHTML = '<div class="ct-empty">正在读取好友变动记录…</div>';
  try {
    const d = await fetchJSON(`/api/contacts/changes?account=${encodeURIComponent(account)}&limit=200`);
    if (gone()) return;
    const evs = d.events || [];
    el('ct-total-badge').textContent = `共 ${evs.length} 条记录`;
    const chNode = el('ct-cnt-changes');
    if (chNode) chNode.textContent = String(evs.length);
    if (!evs.length) {
      el('ct-list').innerHTML = '<div class="ct-empty">暂无后台变动记录<br>软件运行期间，若后续有新增好友、移除好友或改备注，会自动记录在这里。</div>';
      return;
    }
    el('ct-list').innerHTML = evs.map(ev => {
      const k = ev.kind || ev.event_type || '';
      const lbl = CHANGE_LABELS[k] || k || '变动';
      const who = ev.display || ev.username || '';
      const detail = ev.detail || '';
      const tVal = ev.ts || ev.detected_at || 0;
      const tm = tVal ? fmtTs(tVal) : '';
      const isAlert = k === 'peer_deleted_me' || k === 'peer_blocked_me';
      return `<article class="ct-ev-card">` +
        `<span class="ct-pill${isAlert ? ' ct-pill--black' : ''}">${esc(lbl)}</span>` +
        `<div><b>${esc(who)}</b>${detail ? `<div class="ct-subname">${esc(detail)}</div>` : ''}</div>` +
        `<span class="ct-ev-time">${esc(tm)}</span>` +
      `</article>`;
    }).join('');
  } catch (e) {
    if (!gone()) el('ct-list').innerHTML = `<div class="ct-empty">加载失败：${esc(e.message)}</div>`;
  }
}

async function loadList(force) {
  if (gone() || !account) return;
  if (curTab === 'changes') {
    await loadChanges();
    return;
  }
  el('ct-list').innerHTML = '<div class="ct-empty">正在扫描本地通讯录与历史线索…</div>';
  try {
    const qs = new URLSearchParams({ account, tab: curTab, limit: '800' });
    const q = (el('ct-q')?.value || '').trim();
    if (q) qs.set('q', q);
    if (force) qs.set('refresh', '1');
    const d = await fetchJSON(`/api/contacts/list?${qs}`);
    if (gone()) return;
    updateCounts(d.counts, d.changes_count);
    if (!d.has_db) {
      el('ct-total-badge').textContent = '暂无数据库';
      el('ct-list').innerHTML = `<div class="ct-empty">${esc(d.notice || '尚未解密 contact.db 通讯录数据库')}</div>`;
      return;
    }
    const items = d.items || [];
    el('ct-total-badge').textContent = `共 ${d.total || 0} 项`;
    if (!items.length) {
      el('ct-list').innerHTML = q
        ? `<div class="ct-empty">没有匹配「${esc(q)}」的联系人</div>`
        : `<div class="ct-empty">当前「${esc(d.tab_label || '')}」分类暂无记录</div>`;
      return;
    }
    el('ct-list').innerHTML = items.map(renderCard).join('');
  } catch (e) {
    if (!gone()) el('ct-list').innerHTML = `<div class="ct-empty">加载失败：${esc(e.message)}</div>`;
  }
}

function downloadExport(fmt) {
  if (!account || curTab === 'changes') return;
  const qs = new URLSearchParams({ account, tab: curTab, format: fmt });
  const q = (el('ct-q')?.value || '').trim();
  if (q) qs.set('q', q);
  const a = document.createElement('a');
  a.href = `/api/contacts/export?${qs}`;
  a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export async function init() {
  account = getAccount();
  curTab = 'friends';
  if (!account) {
    el('ct-list').innerHTML = '<div class="ct-empty">还没有已解密的账号，请先完成引导解密</div>';
    return;
  }

  el('ct-q')?.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadList(false), 200);
  });

  el('ct-tabs')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.ct-cat');
    if (!btn) return;
    curTab = btn.dataset.tab || 'friends';
    updateTabUI();
    loadList(false);
  });

  el('ct-btn-changes')?.addEventListener('click', () => {
    curTab = 'changes';
    updateTabUI();
    loadChanges();
  });

  el('ct-refresh')?.addEventListener('click', () => loadList(true));
  el('ct-exp-xlsx')?.addEventListener('click', () => downloadExport('xlsx'));
  el('ct-exp-csv')?.addEventListener('click', () => downloadExport('csv'));
  el('ct-exp-json')?.addEventListener('click', () => downloadExport('json'));

  el('ct-list')?.addEventListener('click', async (ev) => {
    const copyBtn = ev.target.closest('[data-copy]');
    if (copyBtn) {
      const val = copyBtn.dataset.copy || '';
      const lbl = copyBtn.dataset.copyLbl || '内容';
      const ok = await copyText(val);
      toast(ok ? `已${lbl}：${val}` : '复制失败', !ok);
      return;
    }
    const chatBtn = ev.target.closest('[data-jump-chat]');
    if (chatBtn) {
      const chat = chatBtn.dataset.jumpChat || '';
      const display = chatBtn.dataset.jumpName || chat;
      const ts = Number(chatBtn.dataset.jumpTs || 0) || 0;
      if (chat) {
        sessionStorage.setItem('siwx-chat-jump', JSON.stringify({ chat, display, ts }));
        go('chat');
      }
      return;
    }
    const snsBtn = ev.target.closest('[data-jump-sns]');
    if (snsBtn) {
      const u = snsBtn.dataset.jumpSns || '';
      if (u) {
        sessionStorage.setItem('siwx-sns-jump-user', u);
        go('sns');
      }
    }
  });

  updateTabUI();
  await loadList(false);
}

export function destroy() {
  clearTimeout(searchTimer);
}
