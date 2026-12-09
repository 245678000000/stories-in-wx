/* 微信收藏本地浏览与导出页 */
const { esc, fetchJSON, copyText, toast, getAccount } = window.SX;

let account = null;
let curKind = '';
let curTag = '';
let starOnly = false;
let searchTimer = null;
let lbItems = [];
let lbIdx = 0;
let _lbKeyHandler = null;

function el(id) { return document.getElementById(id); }
function gone() { return !document.getElementById('fav-page'); }

function favImageUrl(img) {
  const qs = new URLSearchParams({ account: account || '' });
  if (img.md5) qs.set('md5', img.md5);
  if (img.size) qs.set('size', String(img.size));
  if (img.thumb_md5) qs.set('thumb_md5', img.thumb_md5);
  if (img.thumb_size) qs.set('thumb_size', String(img.thumb_size));
  if (img.dataid) qs.set('dataid', img.dataid);
  return `/api/fav/image?${qs}`;
}

function fmtKb(bytes) {
  const n = Number(bytes || 0);
  if (!n) return '';
  if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(n / 1024))} KB`;
}

function renderLb() {
  const box = el('fav-lb');
  if (!box || !lbItems.length) return;
  const cur = lbItems[lbIdx] || lbItems[0];
  el('fav-lb-img').src = cur.src;
  el('fav-lb-cap').textContent = lbItems.length > 1
    ? `${lbIdx + 1} / ${lbItems.length}${cur.label ? ' · ' + cur.label : ''}`
    : (cur.label || '');
  el('fav-lb-prev').classList.toggle('hidden', lbItems.length <= 1);
  el('fav-lb-next').classList.toggle('hidden', lbItems.length <= 1);
}

function openLb(items, idx) {
  const box = el('fav-lb');
  if (!box || !items.length) return;
  lbItems = items;
  lbIdx = Math.max(0, Math.min(idx, items.length - 1));
  renderLb();
  box.classList.remove('hidden');
}

function closeLb() {
  const box = el('fav-lb');
  if (box) box.classList.add('hidden');
  const img = el('fav-lb-img');
  if (img) img.removeAttribute('src');
  lbItems = [];
}

function stepLb(delta) {
  if (lbItems.length <= 1) return;
  lbIdx = (lbIdx + delta + lbItems.length) % lbItems.length;
  renderLb();
}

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
      const imgs = (it.images || []).filter(im => im.md5 || im.thumb_md5).slice(0, 12);
      const imgGrid = imgs.length
        ? `<div class="fav-img-grid ${imgs.length === 1 ? 'single' : (imgs.length === 2 || imgs.length === 4 ? 'cols-2' : 'cols-3')}">` +
          imgs.map((im, idx) => {
            const src = favImageUrl(im);
            const sz = fmtKb(im.size || im.thumb_size);
            const tag = im.kind === 'video_thumb' ? '视频封面' : (sz || (im.fmt ? im.fmt.toUpperCase() : '图片'));
            return `<figure class="fav-img-cell">` +
              `<img class="fav-img" loading="lazy" src="${esc(src)}" data-idx="${idx}" data-label="${esc(tag)}" alt="收藏图片">` +
              (tag ? `<figcaption class="fav-img-badge">${esc(tag)}</figcaption>` : '') +
              `</figure>`;
          }).join('') +
          `</div>`
        : '';
      const atts = (it.attachments || [])
        .filter(a => !a.is_image && (a.title || a.fmt))
        .slice(0, 6)
        .map(a =>
          `<span class="fav-att">📎 ${esc(a.title || a.fmt)}${a.size ? ` (${fmtKb(a.size)})` : ''}</span>`
        ).join('');
      const tagPills = (it.tags || []).map(t => `<span class="fav-att"># ${esc(t)}</span>`).join('');
      const copyPayload = [it.title, it.desc, it.url].filter(Boolean).join('\n');
      return `<article class="fav-card">` +
        `<div class="fav-card-top"><span class="fav-kind">${esc(it.kind_label)}</span>${star}${from}${srcApp}<span class="fav-tm">${esc(it.time_text)}</span></div>` +
        `<div class="fav-title">${esc(it.title)}</div>` +
        desc + imgGrid + link +
        ((loc || atts) ? `<div class="fav-att-list">${loc}${atts}</div>` : '') +
        `<div class="fav-card-foot">${tagPills}<button type="button" class="fav-copy-btn" data-copy="${esc(copyPayload)}">复制内容</button></div>` +
        `</article>`;
    }).join('');

    // 1) 单图模式按自然宽高比精确收紧外框宽度，彻底规避 WebKit/WKWebView max-height 缩放产生右侧白边
    // 2) 为未缓存到本地的图片提供友好降级提示，不留裂图红叉
    el('fav-list').querySelectorAll('img.fav-img').forEach(imgEl => {
      const fitSingleCell = () => {
        const cell = imgEl.closest('.fav-img-grid.single .fav-img-cell');
        if (!cell || !imgEl.naturalWidth || !imgEl.naturalHeight) return;
        const scale = Math.min(460 / imgEl.naturalWidth, 360 / imgEl.naturalHeight, 1);
        const w = Math.max(1, Math.round(imgEl.naturalWidth * scale));
        cell.style.width = `${w}px`;
        imgEl.style.width = '100%';
        imgEl.style.height = 'auto';
      };
      if (imgEl.complete && imgEl.naturalWidth) fitSingleCell();
      else imgEl.addEventListener('load', fitSingleCell, { once: true });

      imgEl.addEventListener('error', () => {
        const cell = imgEl.closest('.fav-img-cell');
        if (!cell) return;
        const lbl = imgEl.dataset.label || '图片';
        cell.classList.add('fav-img-miss');
        cell.innerHTML = `<span class="fav-att">🖼 ${esc(lbl)} 尚未缓存到本地（在微信里点开该收藏后刷新即可显示）</span>`;
      }, { once: true });
    });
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
    const imgEl = ev.target.closest('img.fav-img');
    if (imgEl) {
      const grid = imgEl.closest('.fav-img-grid');
      const allImgs = grid ? Array.from(grid.querySelectorAll('img.fav-img')) : [imgEl];
      const list = allImgs.map(x => ({ src: x.currentSrc || x.src, label: x.dataset.label || '' }));
      openLb(list, Math.max(0, allImgs.indexOf(imgEl)));
      return;
    }
    const btn = ev.target.closest('.fav-copy-btn');
    if (!btn) return;
    const ok = await copyText(btn.dataset.copy || '');
    toast(ok ? '已复制收藏内容' : '复制失败', !ok);
  });

  el('fav-lb-close')?.addEventListener('click', closeLb);
  el('fav-lb-prev')?.addEventListener('click', () => stepLb(-1));
  el('fav-lb-next')?.addEventListener('click', () => stepLb(1));
  el('fav-lb')?.addEventListener('click', (ev) => {
    if (ev.target === el('fav-lb')) closeLb();
  });
  _lbKeyHandler = (ev) => {
    const box = el('fav-lb');
    if (!box || box.classList.contains('hidden')) return;
    if (ev.key === 'Escape') closeLb();
    else if (ev.key === 'ArrowLeft') stepLb(-1);
    else if (ev.key === 'ArrowRight') stepLb(1);
  };
  document.addEventListener('keydown', _lbKeyHandler);

  await loadFavorites();
}

export function destroy() {
  clearTimeout(searchTimer);
  if (_lbKeyHandler) {
    document.removeEventListener('keydown', _lbKeyHandler);
    _lbKeyHandler = null;
  }
}
