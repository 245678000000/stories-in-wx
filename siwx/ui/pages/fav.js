/* 微信收藏本地浏览与导出页 */
const { esc, fetchJSON, copyText, toast, getAccount } = window.SX;

let account = null;
let curKind = '';
let curTag = '';
let starOnly = false;
let searchTimer = null;

function el(id) { return document.getElementById(id); }
function gone() { return !document.getElementById('fav-page'); }

function buildParams() {
  const qs = new URLSearchParams({ account: account || '' });
  const q = (el('fav-q')?.value || '').trim();
  if (q) qs.set('q', q);
  if (curKind) qs.set('kind', curKind);
  if (curTag) qs.set('tag', curTag);
  if (starOnly) qs.set('star', '1');
  return qs;
}

async function loadFavorites() {
  if (gone() || !account) return;
  el('fav-list').innerHTML = '<div class="fav-empty">正在读取本地微信收藏…</div>';
  try {
    const qs = buildParams();
    const d = await fetchJSON(`/api/fav/list?${qs}`);
    if (gone()) return;
    if (!d.has_db) {
      el('fav-sub').textContent = d.notice || '尚未解密收藏数据库';
      el('fav-list').innerHTML = `<div class="fav-empty">${esc(d.notice || '当前账号暂无已解密的收藏库')}<br>在微信中打开「收藏」并点击一次同步后，本地 favorite.db 将自动更新。</div>`;
      return;
    }

    el('fav-sub').textContent = `本地收藏共 ${d.total_all || 0} 条 · 当前显示 ${d.total || 0} 条`;

    // 渲染标签筛选胶囊
    const tagsEl = el('fav-tags');
    const tags = d.tags || [];
    if (tags.length) {
      tagsEl.classList.remove('hidden');
      tagsEl.innerHTML =
        `<button type="button" class="fav-chip ${!curTag ? 'on' : ''}" data-tag="">全部标签</button>` +
        tags.map(t => `<button type="button" class="fav-chip ${curTag === t ? 'on' : ''}" data-tag="${esc(t)}"># ${esc(t)}</button>`).join('');
    } else {
      tagsEl.classList.add('hidden');
    }

    const items = d.items || [];
    if (!items.length) {
      el('fav-list').innerHTML = '<div class="fav-empty">没有符合当前条件的收藏记录</div>';
      return;
    }

    el('fav-list').innerHTML = items.map(it => {
      const star = it.star ? '<span class="fav-star">★ 星标</span>' : '';
      const from = it.from_display ? `<span>来源：${esc(it.from_display)}</span>` : '';
      const srcApp = it.source_app ? `<span>· ${esc(it.source_app)}</span>` : '';
      const desc = it.desc ? `<p class="fav-desc">${esc(it.desc)}</p>` : '';
      const loc = it.location ? `<div class="fav-att">📍 ${esc(it.location)}</div>` : '';
      const link = (it.url && /^https?:\/\//i.test(it.url))
        ? `<a class="fav-link" href="${esc(it.url)}" target="_blank" rel="noreferrer">🔗 ${esc(it.url)}</a>`
        : '';
      const atts = (it.attachments || []).filter(a => a.title || a.fmt).slice(0, 6).map(a =>
        `<span class="fav-att">📎 ${esc(a.title || a.fmt)}${a.size ? ` (${Math.max(1, Math.round(a.size / 1024))} KB)` : ''}</span>`
      ).join('');
      const tagPills = (it.tags || []).map(t => `<span class="fav-att"># ${esc(t)}</span>`).join('');
      const copyPayload = [it.title, it.desc, it.url].filter(Boolean).join('\n');
      return `<article class="fav-card">` +
        `<div class="fav-card-top"><span class="fav-kind">${esc(it.kind_label)}</span>${star}${from}${srcApp}<span class="fav-tm">${esc(it.time_text)}</span></div>` +
        `<div class="fav-title">${esc(it.title)}</div>` +
        desc + link +
        ((loc || atts) ? `<div class="fav-att-list">${loc}${atts}</div>` : '') +
        `<div class="fav-card-foot">${tagPills}<button type="button" class="fav-copy-btn" data-copy="${esc(copyPayload)}">复制内容</button></div>` +
        `</article>`;
    }).join('');
  } catch (e) {
    if (!gone()) {
      el('fav-list').innerHTML = `<div class="fav-empty">加载失败：${esc(e.message)}</div>`;
    }
  }
}

function downloadFavExport(fmt) {
  if (!account) return;
  const qs = buildParams();
  qs.set('format', fmt);
  const a = document.createElement('a');
  a.href = `/api/fav/export?${qs}`;
  a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export async function init() {
  account = getAccount();
  curKind = '';
  curTag = '';
  starOnly = false;
  if (!account) {
    el('fav-list').innerHTML = '<div class="fav-empty">还没有已解密的账号，请先完成引导解密</div>';
    return;
  }

  el('fav-q').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadFavorites, 220);
  });
  el('fav-refresh').addEventListener('click', loadFavorites);
  el('fav-exp-md').addEventListener('click', () => downloadFavExport('markdown'));
  el('fav-exp-html').addEventListener('click', () => downloadFavExport('html'));
  el('fav-exp-json').addEventListener('click', () => downloadFavExport('json'));

  el('fav-kind-chips').addEventListener('click', (ev) => {
    const btn = ev.target.closest('.fav-chip');
    if (!btn) return;
    if (btn.dataset.star) {
      starOnly = !starOnly;
      btn.classList.toggle('on', starOnly);
    } else {
      curKind = btn.dataset.kind || '';
      el('fav-kind-chips').querySelectorAll('.fav-chip:not([data-star])').forEach(b => {
        b.classList.toggle('on', (b.dataset.kind || '') === curKind);
      });
    }
    loadFavorites();
  });

  el('fav-tags').addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-tag]');
    if (!btn) return;
    curTag = btn.dataset.tag || '';
    loadFavorites();
  });

  el('fav-list').addEventListener('click', async (ev) => {
    const btn = ev.target.closest('.fav-copy-btn');
    if (!btn) return;
    const ok = await copyText(btn.dataset.copy || '');
    toast(ok ? '已复制收藏内容' : '复制失败', !ok);
  });

  await loadFavorites();
}

export function destroy() {
  clearTimeout(searchTimer);
}
