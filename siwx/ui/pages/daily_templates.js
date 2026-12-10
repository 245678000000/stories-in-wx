/* AI 群聊日报 —— 五套去 AI 味的出版级中文排版 + 服务端 2x 高清长图与一键剪贴板拷贝。
 *
 * 审美原则：
 * 1. 纯正中文编排，杜绝洋泾浜中英混排标签（无 COVER STORIES / KEY TAKEAWAY / LIVE BRIEF）；
 * 2. 克制留白与清晰字阶，杜绝廉价大面积荧光绿渐变、霓虹发光与虚假热度打分；
 * 3. 导出 PNG 与「复制长图」均走本机后端 Chromium 2x Retina 渲染，彻底绕开 WKWebView
 *    canvas.toBlob 报错 `The operation is insecure.`，并支持一键写入系统剪贴板。
 */

const LEGACY_MAP = {
  classic: 'editorial',
  'ai-magazine': 'editorial',
  'wechat-feed': 'wechat-card',
  'paper-daily': 'morning-paper',
  'command-center': 'slate-brief',
  'workbench-3col': 'desk-board',
};

export function normalizeTemplateId(tid) {
  const k = String(tid || '').trim();
  if (['editorial', 'wechat-card', 'morning-paper', 'slate-brief', 'desk-board'].includes(k)) return k;
  return LEGACY_MAP[k] || 'editorial';
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function safeUrl(u) {
  const s = String(u || '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

function hostOf(url) {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
}

function avatarUrl(account, wxid) {
  if (!account || !wxid) return '';
  return `/api/chat/avatar?account=${encodeURIComponent(account)}&username=${encodeURIComponent(wxid)}`;
}

function firstGrapheme(str, fallback = '?') {
  const s = String(str || '').trim();
  if (!s) return fallback;
  const ch = Array.from(s)[0] || fallback;
  return ch.toUpperCase();
}

function stripLoneSurrogates(s) {
  let out = '';
  const str = String(s || '');
  for (let i = 0; i < str.length; i++) {
    const code = str.charCodeAt(i);
    if (code >= 0xD800 && code <= 0xDBFF) {
      const next = i + 1 < str.length ? str.charCodeAt(i + 1) : 0;
      if (next >= 0xDC00 && next <= 0xDFFF) {
        out += str[i] + str[i + 1];
        i++;
      }
      continue;
    }
    if (code >= 0xDC00 && code <= 0xDFFF) continue;
    out += str[i];
  }
  return out;
}

function avatarHtml(account, wxid, name, cls = 'dr-ava') {
  const initial = firstGrapheme(name, '?');
  const src = avatarUrl(account, wxid);
  return `<span class="${cls}"><span>${esc(initial)}</span>${src ? `<img src="${esc(src)}" alt="" data-dr-ava="1">` : ''}</span>`;
}

function hourlyChartHtml(hourly, dark = false) {
  const arr = Array.isArray(hourly) && hourly.length === 24 ? hourly : new Array(24).fill(0);
  const mx = Math.max(1, ...arr);
  return `<div class="dr-hbars ${dark ? 'dark' : ''}">` + arr.map((v, h) => {
    const pct = v > 0 ? Math.max(10, Math.round((v / mx) * 100)) : 4;
    const hot = v > 0 && v >= mx * 0.7 ? 'hot' : '';
    const tick = h % 6 === 0 ? `<i>${String(h).padStart(2, '0')}时</i>` : '';
    return `<div class="dr-hbar-col"><span class="dr-hbar ${hot}" style="height:${pct}%"></span>${tick}</div>`;
  }).join('') + '</div>';
}

/* ── 样例数据（用于未生成前点「预览样式」直观查看排版质感）──────────── */
export function buildSampleReport(chatDisplay = '产品与技术交流群') {
  return {
    id: 'sample_preview',
    is_sample: true,
    account: '',
    chat: 'sample@chatroom',
    display: chatDisplay || '产品与技术交流群',
    date_info: {
      mode: 'today',
      range_label: '今日',
      date_label: '版式样例 · 今日记录',
      date_key: 'sample',
    },
    template_id: 'editorial',
    source: 'sample',
    created_at: Math.floor(Date.now() / 1000),
    engine: { name: '版式预览', model: '' },
    stats: {
      total: 128,
      selected_total: 128,
      counts: { text: 86, image: 14, sticker: 9, video: 2, voice: 5, share: 9, system: 3 },
      voice_transcribed: 5,
      active_member_count: 19,
      hourly: [0, 0, 0, 0, 0, 0, 1, 3, 7, 16, 22, 14, 6, 8, 12, 11, 8, 5, 4, 6, 3, 2, 0, 0],
      peak_hour: 10,
      peak_hour_label: '10:00 - 11:00',
      top_members: [
        { name: '林舟', sender_wxid: '', count: 29, ratio: 23.2 },
        { name: '陈默', sender_wxid: '', count: 21, ratio: 16.8 },
        { name: '苏禾', sender_wxid: '', count: 16, ratio: 12.8 },
        { name: '周宁', sender_wxid: '', count: 12, ratio: 9.6 },
      ],
      feed_samples: [
        { sender: '林舟', sender_wxid: '', time: '09:42', bucket: 'text', text: '把本地语音离线转写接进日报后，早上几分钟就能把昨天两百多条群聊过完。' },
        { sender: '陈默', sender_wxid: '', time: '10:15', bucket: 'share', text: '分享文章：端侧大模型加速实测记录' },
        { sender: '苏禾', sender_wxid: '', time: '10:28', bucket: 'text', text: '关键是不用把整段记录传给第三方机器人，本机只读归档更放心。' },
        { sender: '周宁', sender_wxid: '', time: '14:06', bucket: 'text', text: '长图排版越克制越耐看，直接复制到剪贴板贴回群里最顺手。' },
      ],
    },
    content: {
      headline: '本地只读日报流程与离线语音转写成为今日主线',
      summary: '今天群内主要讨论了两件事：一是如何用纯本地只读方式把高频大群沉淀成可读日报，避免云端机器人带来的隐私与风控顾虑；二是离线语音转文字在群聊整理中的实测表现。',
      mood: '务实讨论',
      keywords: ['群聊日报', '本地只读', '离线语音', '长图排版'],
      topics: [
        {
          title: '纯本地只读与云端群机器人的边界取舍',
          tag: '产品讨论',
          summary: '林舟和苏禾对比了市面上常见的云端群机器人与本机只读整理方案。大家倾向只做本机读取、定时静默归档，不自动代发群消息，需要分享时由人手动复制长图发群。',
          participants: ['林舟', '苏禾', '周宁'],
          time_span: '09:30 - 11:20',
          conclusion: '共识清晰：坚持纯本地只读归档，不触碰微信发消息接口。',
        },
        {
          title: '离线语音转文字接入日报的实测反馈',
          tag: '经验分享',
          summary: '针对爱发长语音的群成员，陈默分享了本机离线转写并复用本地缓存的做法，实测长语音转写后可直接并入每日摘要与全文搜索。',
          participants: ['陈默', '林舟'],
          time_span: '14:00 - 15:10',
          conclusion: '已验证可用，重复整理时直接读本地缓存几乎无等待。',
        },
      ],
      highlights: [
        { title: '高清长图支持直接写入系统剪贴板', detail: '点一下即可在微信里粘贴发送，不再需要先保存到桌面再拖拽。', sender: '林舟', time: '10:45', level: 'high' },
        { title: '定时自动日报可按最低消息数跳过冷群', detail: '晚间静默归档时若某群当日发言很少会自动跳过，避免堆出空日报。', sender: '周宁', time: '16:20', level: 'normal' },
      ],
      qa: [
        { question: '怎么把日报直接发给群友，既清晰又省事？', asker: '苏禾', answer: '在预览窗口直接点「复制长图」，切回微信群粘贴即可；发长文留档可选「导出 HTML」。', answerers: ['林舟', '陈默'], status: 'solved' },
      ],
      resources: [
        { title: '端侧大模型加速实测记录', category: '文章', url: 'https://example.com/local-ai-guide', sharer: '陈默', note: '整理了不同内存规格下的本地推理速度对比' },
        { title: '中文长图阅读字号与留白规范', category: '资料', url: '', sharer: '周宁', note: '400px 手机端长图的行高、字距与段间距建议' },
      ],
      quotes: [
        { speaker: '苏禾', quote: '好的群聊整理不是把废话缩写一遍，而是把真正值得留下来的观点、答案和链接打捞出来。', context: '讨论日报信息密度时提出', time: '10:31' },
      ],
      members: [
        { name: '林舟', sender_wxid: '', count: 29, ratio: 23.2, role_tag: '发起讨论', contribution: '拆解本地只读与长图复制的完整流程' },
        { name: '陈默', sender_wxid: '', count: 21, ratio: 16.8, role_tag: '分享资料', contribution: '补充离线语音与端侧加速实测经验' },
        { name: '苏禾', sender_wxid: '', count: 16, ratio: 12.8, role_tag: '提出需求', contribution: '明确隐私边界与群内阅读体验诉求' },
        { name: '周宁', sender_wxid: '', count: 12, ratio: 9.6, role_tag: '排版建议', contribution: '提出克制留白与精简版式方向' },
      ],
      action_items: ['给日常最常看的 3 个群开启每晚 22:00 定时归档'],
    },
  };
}

/* ── 公共素雅子块（无多余装饰、统一中文语义）────────────────────────── */

function blockQa(qaList) {
  if (!qaList || !qaList.length) return '';
  return '<div class="dr-qa-list">' + qaList.map(q => `
    <div class="dr-qa-item">
      <div class="dr-qa-q"><span class="dr-qa-tag q">问</span><div><b>${esc(q.question || '')}</b>${q.asker ? `<em>${esc(q.asker)} 提出</em>` : ''}</div></div>
      <div class="dr-qa-a"><span class="dr-qa-tag a">答</span><div><p>${esc(q.answer || '')}</p>${(q.answerers && q.answerers.length) ? `<em>${esc(q.answerers.join('、'))} 回复</em>` : ''}</div></div>
    </div>`).join('') + '</div>';
}

function blockResources(resources) {
  if (!resources || !resources.length) return '';
  return '<div class="dr-res-list">' + resources.map(r => {
    const url = safeUrl(r.url);
    const host = url ? hostOf(url) : '';
    const titleHtml = url
      ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(r.title || url)}</a>`
      : `<span>${esc(r.title || '')}</span>`;
    return `
      <div class="dr-res-item">
        <div class="dr-res-top">
          <span class="dr-cat">${esc(r.category || '资料')}</span>
          <b class="dr-res-title">${titleHtml}</b>
        </div>
        ${r.note ? `<p class="dr-res-note">${esc(r.note)}</p>` : ''}
        <div class="dr-res-foot">
          ${r.sharer ? `<span>${esc(r.sharer)} 分享</span>` : ''}
          ${host ? `<span class="mono">${esc(host)}</span>` : ''}
        </div>
      </div>`;
  }).join('') + '</div>';
}

function blockQuotes(quotes) {
  if (!quotes || !quotes.length) return '';
  return '<div class="dr-quote-list">' + quotes.map(qt => `
    <blockquote class="dr-quote-item">
      <p>“${esc(qt.quote || '')}”</p>
      <footer>
        <b>${esc(qt.speaker || '群友')}</b>
        ${qt.time ? `<span>${esc(qt.time)}</span>` : ''}
        ${qt.context ? `<i>· ${esc(qt.context)}</i>` : ''}
      </footer>
    </blockquote>`).join('') + '</div>';
}

function blockMembers(members, account, limit = 6) {
  if (!members || !members.length) return '';
  const list = members.slice(0, limit);
  return '<div class="dr-mem-list">' + list.map((m) => `
    <div class="dr-mem-item">
      ${avatarHtml(account, m.sender_wxid, m.name, 'dr-ava')}
      <div class="dr-mem-info">
        <div class="dr-mem-top">
          <b>${esc(m.name || '')}</b>
          ${m.role_tag ? `<span class="dr-role">${esc(m.role_tag)}</span>` : ''}
          <span class="dr-mem-cnt">${esc(m.count || 0)} 条</span>
        </div>
        ${m.contribution ? `<p>${esc(m.contribution)}</p>` : ''}
      </div>
    </div>`).join('') + '</div>';
}

/* ── 版式 1：极简刊物（editorial · 640px · 默认推荐，彻底去 AI 味）──── */
function tplEditorial(rep) {
  const c = rep.content || {};
  const st = rep.stats || {};
  const di = rep.date_info || {};
  const acc = rep.account || '';
  return `
  <article class="dr-doc dr-tpl-ed">
    <header class="ed-head">
      <div class="ed-top">
        <span class="ed-group">${esc(rep.display || '群聊日报')}</span>
        <span class="ed-date">${esc(di.date_label || '')}</span>
      </div>
      <h1>${esc(c.headline || rep.display || '群聊日报')}</h1>
      ${c.summary ? `<p class="ed-summary">${esc(c.summary)}</p>` : ''}
      <div class="ed-facts">
        <span>共 <b>${esc(st.total || 0)}</b> 条消息</span>
        <span><b>${esc(st.active_member_count || 0)}</b> 位成员发言</span>
        ${(c.topics && c.topics.length) ? `<span><b>${esc(c.topics.length)}</b> 个核心话题</span>` : ''}
        ${st.peak_hour_label && st.peak_hour_label !== '暂无' ? `<span>高峰 ${esc(st.peak_hour_label)}</span>` : ''}
      </div>
    </header>

    <div class="ed-body">
      ${(c.topics && c.topics.length) ? `
      <section class="ed-sec">
        <h2 class="ed-sec-t">今日话题</h2>
        <div class="ed-topics">${c.topics.map((t, i) => `
          <div class="ed-topic">
            <div class="ed-topic-meta">
              <span class="ed-idx">${String(i + 1).padStart(2, '0')}</span>
              ${t.tag ? `<span class="ed-tag">${esc(t.tag)}</span>` : ''}
              ${t.time_span ? `<span class="ed-time">${esc(t.time_span)}</span>` : ''}
            </div>
            <h3>${esc(t.title)}</h3>
            <p>${esc(t.summary || '')}</p>
            ${t.conclusion ? `<div class="ed-note"><b>小结：</b>${esc(t.conclusion)}</div>` : ''}
            ${(t.participants && t.participants.length) ? `<div class="ed-who">参与：${esc(t.participants.join('、'))}</div>` : ''}
          </div>`).join('')}</div>
      </section>` : ''}

      ${(c.highlights && c.highlights.length) ? `
      <section class="ed-sec">
        <h2 class="ed-sec-t">重要动态</h2>
        <div class="ed-hl-list">${c.highlights.map(h => `
          <div class="ed-hl">
            <div class="ed-hl-head"><b>${esc(h.title || '')}</b><span>${esc([h.sender, h.time].filter(Boolean).join(' · '))}</span></div>
            <p>${esc(h.detail || '')}</p>
          </div>`).join('')}</div>
      </section>` : ''}

      ${(c.qa && c.qa.length) ? `<section class="ed-sec"><h2 class="ed-sec-t">问题与解答</h2>${blockQa(c.qa)}</section>` : ''}
      ${(c.resources && c.resources.length) ? `<section class="ed-sec"><h2 class="ed-sec-t">参考资料与链接</h2>${blockResources(c.resources)}</section>` : ''}
      ${(c.quotes && c.quotes.length) ? `<section class="ed-sec"><h2 class="ed-sec-t">原话摘录</h2>${blockQuotes(c.quotes)}</section>` : ''}
      ${(c.members && c.members.length) ? `<section class="ed-sec"><h2 class="ed-sec-t">活跃成员</h2>${blockMembers(c.members, acc, 6)}</section>` : ''}
      ${(c.action_items && c.action_items.length) ? `
      <section class="ed-sec">
        <h2 class="ed-sec-t">后续待办</h2>
        <ul class="ed-todos">${c.action_items.map(a => `<li>${esc(a)}</li>`).join('')}</ul>
      </section>` : ''}
    </div>

    <footer class="ed-foot">
      <span>${esc(rep.display || '群聊日报')}</span>
      <span>本地整理 · ${esc(di.range_label || '今日')}</span>
    </footer>
  </article>`;
}

/* ── 版式 2：微信精选（wechat-card · 400px · 群内分享最自然）─────────── */
function tplWechatCard(rep) {
  const c = rep.content || {};
  const st = rep.stats || {};
  const di = rep.date_info || {};
  const acc = rep.account || '';
  const samples = st.feed_samples || [];
  return `
  <article class="dr-doc dr-tpl-wx">
    <div class="wx-bar">
      <b>${esc(rep.display || '群聊日报')}</b>
      <span>${esc(di.date_label || '')} · ${esc(st.total || 0)} 条消息 · ${esc(st.active_member_count || 0)} 人发言</span>
    </div>

    <div class="wx-wrap">
      <div class="wx-card wx-lead">
        <div class="wx-lead-tag">今日导读</div>
        <h1>${esc(c.headline || '')}</h1>
        ${c.summary ? `<p>${esc(c.summary)}</p>` : ''}
      </div>

      ${samples.length ? `
      <div class="wx-sec-cap">群内原声</div>
      <div class="wx-bubbles">${samples.slice(0, 5).map(m => `
        <div class="wx-msg">
          ${avatarHtml(acc, m.sender_wxid, m.sender, 'dr-ava wx-ava')}
          <div class="wx-msg-body">
            <div class="wx-msg-head"><b>${esc(m.sender)}</b><span>${esc(m.time || '')}</span></div>
            <div class="wx-bubble">${esc(m.text || '')}</div>
          </div>
        </div>`).join('')}</div>` : ''}

      ${(c.topics && c.topics.length) ? `
      <div class="wx-sec-cap">核心话题</div>
      ${c.topics.map(t => `
        <div class="wx-card">
          <div class="wx-card-meta">${esc([t.tag, t.time_span].filter(Boolean).join(' · '))}</div>
          <h3>${esc(t.title)}</h3>
          <p>${esc(t.summary || '')}</p>
          ${t.conclusion ? `<div class="wx-note">小结：${esc(t.conclusion)}</div>` : ''}
        </div>`).join('')}` : ''}

      ${(c.highlights && c.highlights.length) ? `
      <div class="wx-sec-cap">重要动态</div>
      <div class="wx-card">${c.highlights.map(h => `
        <div class="wx-line">
          <b>${esc(h.title)}</b>
          <p>${esc(h.detail)}</p>
          <span>${esc([h.sender, h.time].filter(Boolean).join(' · '))}</span>
        </div>`).join('')}</div>` : ''}

      ${(c.qa && c.qa.length) ? `<div class="wx-sec-cap">问题与解答</div><div class="wx-card">${blockQa(c.qa)}</div>` : ''}
      ${(c.resources && c.resources.length) ? `<div class="wx-sec-cap">分享资料</div><div class="wx-card">${blockResources(c.resources)}</div>` : ''}
      ${(c.quotes && c.quotes.length) ? `<div class="wx-sec-cap">原话摘录</div><div class="wx-card">${blockQuotes(c.quotes)}</div>` : ''}
      ${(c.members && c.members.length) ? `<div class="wx-sec-cap">活跃成员</div><div class="wx-card">${blockMembers(c.members, acc, 5)}</div>` : ''}
    </div>

    <footer class="ed-foot wx-foot">
      <span>${esc(rep.display || '')}</span>
      <span>${esc(di.range_label || '今日')}整理</span>
    </footer>
  </article>`;
}

/* ── 版式 3：晨报纸刊（morning-paper · 410px · 再生米纸报刊感）──────── */
function tplMorningPaper(rep) {
  const c = rep.content || {};
  const st = rep.stats || {};
  const di = rep.date_info || {};
  const acc = rep.account || '';
  return `
  <article class="dr-doc dr-tpl-paper">
    <header class="pp-mast">
      <div class="pp-rule-double"></div>
      <div class="pp-edition"><span>群聊晨报</span><span>${esc(di.date_label || '')}</span></div>
      <div class="pp-name">${esc(rep.display || '群聊日报')}</div>
      <div class="pp-stats">共 ${esc(st.total || 0)} 条发言 · ${esc(st.active_member_count || 0)} 位群友参与${c.mood ? ' · ' + esc(c.mood) : ''}</div>
      <div class="pp-rule-thin"></div>
    </header>

    <div class="pp-body">
      <section class="pp-lead">
        <h1>${esc(c.headline || '')}</h1>
        ${c.summary ? `<p class="pp-deck">${esc(c.summary)}</p>` : ''}
      </section>

      ${(c.topics && c.topics.length) ? `
      <section class="pp-sec">
        <h2 class="pp-sec-t">头版讨论</h2>
        ${c.topics.map(t => `
          <div class="pp-item">
            <h3>${esc(t.title)}</h3>
            <div class="pp-byline">${esc([t.tag, t.time_span, (t.participants || []).join('、')].filter(Boolean).join(' ｜ '))}</div>
            <p>${esc(t.summary || '')}</p>
            ${t.conclusion ? `<p class="pp-note">【小结】${esc(t.conclusion)}</p>` : ''}
          </div>`).join('')}
      </section>` : ''}

      ${(c.quotes && c.quotes.length) ? `<section class="pp-sec"><h2 class="pp-sec-t">原话摘录</h2>${blockQuotes(c.quotes)}</section>` : ''}

      ${(c.highlights && c.highlights.length) ? `
      <section class="pp-sec">
        <h2 class="pp-sec-t">简讯</h2>
        <ul class="pp-briefs">${c.highlights.map(h => `<li><b>${esc(h.title)}</b>：${esc(h.detail)}${h.sender ? `（${esc(h.sender)}）` : ''}</li>`).join('')}</ul>
      </section>` : ''}

      ${(c.qa && c.qa.length) ? `<section class="pp-sec"><h2 class="pp-sec-t">问答录</h2>${blockQa(c.qa)}</section>` : ''}
      ${(c.resources && c.resources.length) ? `<section class="pp-sec"><h2 class="pp-sec-t">资料索引</h2>${blockResources(c.resources)}</section>` : ''}
      ${(c.members && c.members.length) ? `<section class="pp-sec"><h2 class="pp-sec-t">活跃群友</h2>${blockMembers(c.members, acc, 5)}</section>` : ''}
    </div>

    <footer class="ed-foot pp-foot">
      <span>晨报纸刊版</span>
      <span>${esc(di.date_label || '')}</span>
    </footer>
  </article>`;
}

/* ── 版式 4：静夜深色（slate-brief · 420px · 克制炭灰暗色，无荧光）──── */
function tplSlateBrief(rep) {
  const c = rep.content || {};
  const st = rep.stats || {};
  const di = rep.date_info || {};
  const acc = rep.account || '';
  return `
  <article class="dr-doc dr-tpl-slate">
    <header class="sl-head">
      <div class="sl-top">
        <span>${esc(rep.display || '群聊日报')}</span>
        <span>${esc(di.date_label || '')}</span>
      </div>
      <h1>${esc(c.headline || '')}</h1>
      ${c.summary ? `<p class="sl-sum">${esc(c.summary)}</p>` : ''}
      <div class="sl-kpis">
        <div><b>${esc(st.total || 0)}</b><span>消息数</span></div>
        <div><b>${esc(st.active_member_count || 0)}</b><span>发言人数</span></div>
        <div><b>${esc((c.topics || []).length)}</b><span>核心话题</span></div>
        <div><b>${esc(st.peak_hour !== null && st.peak_hour !== undefined ? String(st.peak_hour).padStart(2, '0') + '时' : '—')}</b><span>高峰时段</span></div>
      </div>
    </header>

    <div class="sl-body">
      <section class="sl-card">
        <div class="sl-card-t">全天发言分布</div>
        ${hourlyChartHtml(st.hourly, true)}
      </section>

      ${(c.topics && c.topics.length) ? `
      <section class="sl-card">
        <div class="sl-card-t">今日话题</div>
        ${c.topics.map((t, i) => `
          <div class="sl-topic">
            <div class="sl-tmeta"><span>${String(i + 1).padStart(2, '0')}</span>${t.tag ? `<span>${esc(t.tag)}</span>` : ''}${t.time_span ? `<span>${esc(t.time_span)}</span>` : ''}</div>
            <h3>${esc(t.title)}</h3>
            <p>${esc(t.summary || '')}</p>
            ${t.conclusion ? `<div class="sl-note">小结：${esc(t.conclusion)}</div>` : ''}
          </div>`).join('')}
      </section>` : ''}

      ${(c.highlights && c.highlights.length) ? `
      <section class="sl-card">
        <div class="sl-card-t">重要动态</div>
        ${c.highlights.map(h => `
          <div class="sl-hl">
            <b>${esc(h.title)}</b>
            <p>${esc(h.detail)}</p>
            <span>${esc([h.sender, h.time].filter(Boolean).join(' · '))}</span>
          </div>`).join('')}
      </section>` : ''}

      ${(c.qa && c.qa.length) ? `<section class="sl-card"><div class="sl-card-t">问题与解答</div>${blockQa(c.qa)}</section>` : ''}
      ${(c.resources && c.resources.length) ? `<section class="sl-card"><div class="sl-card-t">参考资料</div>${blockResources(c.resources)}</section>` : ''}
      ${(c.quotes && c.quotes.length) ? `<section class="sl-card"><div class="sl-card-t">原话摘录</div>${blockQuotes(c.quotes)}</section>` : ''}
      ${(c.members && c.members.length) ? `<section class="sl-card"><div class="sl-card-t">活跃成员</div>${blockMembers(c.members, acc, 5)}</section>` : ''}
    </div>

    <footer class="ed-foot sl-foot">
      <span>${esc(rep.display || '')}</span>
      <span>本地整理 · ${esc(di.range_label || '')}</span>
    </footer>
  </article>`;
}

/* ── 版式 5：宽屏总览（desk-board · 1120px · 瑞士网格主副双栏）──────── */
function tplDeskBoard(rep) {
  const c = rep.content || {};
  const st = rep.stats || {};
  const di = rep.date_info || {};
  const acc = rep.account || '';
  return `
  <article class="dr-doc dr-tpl-desk">
    <header class="dk-head">
      <div class="dk-head-main">
        <div class="dk-eyebrow">${esc(rep.display || '群聊日报')} · ${esc(di.date_label || '')}</div>
        <h1>${esc(c.headline || '')}</h1>
        ${c.summary ? `<p>${esc(c.summary)}</p>` : ''}
      </div>
      <div class="dk-kpis">
        <div><b>${esc(st.total || 0)}</b><span>消息总数</span></div>
        <div><b>${esc(st.active_member_count || 0)}</b><span>参与成员</span></div>
        <div><b>${esc((c.topics || []).length)}</b><span>话题数</span></div>
        <div><b>${esc(st.peak_hour_label || '暂无')}</b><span>活跃高峰</span></div>
      </div>
    </header>

    <div class="dk-grid">
      <!-- 左侧主栏：核心讨论、重要动态与问答 -->
      <div class="dk-main">
        ${(c.topics && c.topics.length) ? `
        <section class="dk-panel">
          <h2 class="ed-sec-t">今日话题</h2>
          <div class="ed-topics">${c.topics.map((t, i) => `
            <div class="ed-topic">
              <div class="ed-topic-meta">
                <span class="ed-idx">${String(i + 1).padStart(2, '0')}</span>
                ${t.tag ? `<span class="ed-tag">${esc(t.tag)}</span>` : ''}
                ${t.time_span ? `<span class="ed-time">${esc(t.time_span)}</span>` : ''}
              </div>
              <h3>${esc(t.title)}</h3>
              <p>${esc(t.summary || '')}</p>
              ${t.conclusion ? `<div class="ed-note"><b>小结：</b>${esc(t.conclusion)}</div>` : ''}
              ${(t.participants && t.participants.length) ? `<div class="ed-who">参与：${esc(t.participants.join('、'))}</div>` : ''}
            </div>`).join('')}</div>
        </section>` : ''}

        ${(c.highlights && c.highlights.length) ? `
        <section class="dk-panel">
          <h2 class="ed-sec-t">重要动态</h2>
          <div class="ed-hl-list">${c.highlights.map(h => `
            <div class="ed-hl">
              <div class="ed-hl-head"><b>${esc(h.title || '')}</b><span>${esc([h.sender, h.time].filter(Boolean).join(' · '))}</span></div>
              <p>${esc(h.detail || '')}</p>
            </div>`).join('')}</div>
        </section>` : ''}

        ${(c.qa && c.qa.length) ? `<section class="dk-panel"><h2 class="ed-sec-t">问题与解答</h2>${blockQa(c.qa)}</section>` : ''}
      </div>

      <!-- 右侧副栏：时段分布、参考资料、原话与活跃成员 -->
      <aside class="dk-side">
        <section class="dk-panel">
          <h2 class="ed-sec-t">24 小时发言分布</h2>
          ${hourlyChartHtml(st.hourly, false)}
        </section>
        ${(c.resources && c.resources.length) ? `<section class="dk-panel"><h2 class="ed-sec-t">参考资料</h2>${blockResources(c.resources)}</section>` : ''}
        ${(c.quotes && c.quotes.length) ? `<section class="dk-panel"><h2 class="ed-sec-t">原话摘录</h2>${blockQuotes(c.quotes)}</section>` : ''}
        ${(c.members && c.members.length) ? `<section class="dk-panel"><h2 class="ed-sec-t">活跃成员</h2>${blockMembers(c.members, acc, 6)}</section>` : ''}
        ${(c.action_items && c.action_items.length) ? `
        <section class="dk-panel">
          <h2 class="ed-sec-t">后续待办</h2>
          <ul class="ed-todos">${c.action_items.map(a => `<li>${esc(a)}</li>`).join('')}</ul>
        </section>` : ''}
      </aside>
    </div>

    <footer class="ed-foot">
      <span>${esc(rep.display || '')}</span>
      <span>本地只读整理 · ${esc(di.date_label || '')}</span>
    </footer>
  </article>`;
}

export function renderDailyTemplate(report, templateId) {
  const tid = normalizeTemplateId(templateId || report?.template_id);
  switch (tid) {
    case 'wechat-card': return tplWechatCard(report);
    case 'morning-paper': return tplMorningPaper(report);
    case 'slate-brief': return tplSlateBrief(report);
    case 'desk-board': return tplDeskBoard(report);
    case 'editorial':
    default:
      return tplEditorial(report);
  }
}

/* ── 五套版式统一内联样式表（页内预览 / 离线 HTML / 后端 2x PNG 完全共用）── */
export const REPORT_STYLES = `
.dr-doc{font-family:-apple-system,"Segoe UI Variable Text","Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei UI","Microsoft YaHei","Segoe UI Emoji",system-ui,sans-serif;color:#1b1e1c;line-height:1.72;box-sizing:border-box;text-align:left;-webkit-font-smoothing:antialiased;overflow-wrap:anywhere;word-break:break-word;}
.dr-doc *{box-sizing:border-box;}
.dr-doc h1,.dr-doc h2,.dr-doc h3,.dr-doc h4,.dr-doc p{margin:0;}
.dr-doc a{color:#16684b;text-decoration:none;border-bottom:1px solid rgba(22,104,75,.28);}
.dr-doc a:hover{border-bottom-color:#16684b;}
.dr-ava{width:30px;height:30px;border-radius:6px;background:#edf0ee;color:#3d4a43;font-weight:700;font-size:12px;display:inline-flex;align-items:center;justify-content:center;position:relative;overflow:hidden;flex:none;}
.dr-ava img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;}
.ed-foot{display:flex;justify-content:space-between;align-items:center;padding:15px 28px;font-size:11.5px;color:#8c948f;border-top:1px solid #eceee9;}

/* 公共克制子组件 */
.dr-qa-list{display:flex;flex-direction:column;gap:14px;}
.dr-qa-item{padding-bottom:14px;border-bottom:1px solid #efefef;}
.dr-qa-item:last-child{padding-bottom:0;border-bottom:0;}
.dr-qa-q,.dr-qa-a{display:flex;gap:10px;align-items:flex-start;}
.dr-qa-a{margin-top:8px;}
.dr-qa-tag{width:20px;height:20px;border-radius:4px;font-size:11px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;flex:none;margin-top:2px;}
.dr-qa-tag.q{background:#f3f1ec;color:#6c5c40;}
.dr-qa-tag.a{background:#eaf4ef;color:#16684b;}
.dr-qa-item b{font-size:14px;font-weight:600;color:#191c1a;display:block;line-height:1.5;}
.dr-qa-item p{font-size:13.5px;color:#3f4742;line-height:1.65;}
.dr-qa-item em{display:block;font-style:normal;font-size:11.5px;color:#8c948f;margin-top:3px;}

.dr-res-list{display:flex;flex-direction:column;gap:11px;}
.dr-res-item{padding:11px 13px;border:1px solid #ebeeec;border-radius:8px;background:#fcfdfc;}
.dr-res-top{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;}
.dr-cat{font-size:11px;font-weight:600;color:#5c6861;background:#eff2f0;padding:1px 7px;border-radius:4px;flex:none;}
.dr-res-title{font-size:13.5px;font-weight:600;color:#191c1a;word-break:break-word;}
.dr-res-note{font-size:12.5px;color:#5b645f;margin-top:5px;line-height:1.6;}
.dr-res-foot{display:flex;gap:12px;font-size:11.5px;color:#8e9691;margin-top:5px;flex-wrap:wrap;}

.dr-quote-list{display:flex;flex-direction:column;gap:12px;}
.dr-quote-item{margin:0;padding:2px 0 2px 14px;border-left:2px solid #2b6e52;}
.dr-quote-item p{font-size:14px;color:#1d2220;line-height:1.7;}
.dr-quote-item footer{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:6px;font-size:12px;color:#78817c;}
.dr-quote-item footer b{font-weight:600;color:#3d4641;}
.dr-quote-item footer i{font-style:normal;color:#8e9691;}

.dr-mem-list{display:flex;flex-direction:column;gap:12px;}
.dr-mem-item{display:flex;align-items:flex-start;gap:10px;}
.dr-mem-info{flex:1;min-width:0;}
.dr-mem-top{display:flex;align-items:center;gap:7px;flex-wrap:wrap;}
.dr-mem-top b{font-size:13.5px;font-weight:600;color:#1b1e1c;}
.dr-role{font-size:11px;color:#5b6760;background:#f0f2f0;padding:1px 7px;border-radius:4px;}
.dr-mem-cnt{margin-left:auto;font-size:12px;color:#848d88;font-variant-numeric:tabular-nums;}
.dr-mem-info p{font-size:12.5px;color:#5b645f;margin-top:3px;line-height:1.55;}

.dr-hbars{display:grid;grid-template-columns:repeat(24,1fr);gap:3px;align-items:end;height:66px;padding:10px 4px 18px;background:#f7f8f7;border-radius:8px;position:relative;}
.dr-hbar-col{height:100%;display:flex;align-items:flex-end;position:relative;}
.dr-hbar{width:100%;border-radius:2px 2px 0 0;background:#d3ddd7;display:block;}
.dr-hbar.hot{background:#1b6e4f;}
.dr-hbar-col i{position:absolute;bottom:-16px;left:0;font-style:normal;font-size:9.5px;color:#8c948f;white-space:nowrap;}
.dr-hbars.dark{background:#191c1f;}
.dr-hbars.dark .dr-hbar{background:#30373d;}
.dr-hbars.dark .dr-hbar.hot{background:#46a87a;}
.dr-hbars.dark .dr-hbar-col i{color:#6f7880;}

/* 1. 极简刊物 (editorial · 640px) */
.dr-tpl-ed{width:640px;max-width:100%;background:#ffffff;border:1px solid #e6e8e5;border-radius:10px;overflow:hidden;}
.ed-head{padding:34px 36px 24px;border-bottom:1px solid #ebedeb;}
.ed-top{display:flex;justify-content:space-between;align-items:center;font-size:12px;color:#78817c;letter-spacing:.02em;padding-bottom:14px;border-bottom:1px solid #1b1e1c;}
.ed-group{font-weight:700;color:#1b1e1c;}
.ed-head h1{font-size:24px;line-height:1.38;font-weight:800;color:#121513;margin-top:20px;letter-spacing:-.01em;}
.ed-summary{font-size:14.5px;line-height:1.8;color:#414a45;margin-top:14px;}
.ed-facts{display:flex;gap:18px;flex-wrap:wrap;margin-top:18px;padding-top:14px;border-top:1px solid #f0f2f0;font-size:12.5px;color:#737c77;}
.ed-facts b{color:#16684b;font-weight:700;}
.ed-body{padding:28px 36px 32px;display:flex;flex-direction:column;gap:28px;}
.ed-sec-t{font-size:13px;font-weight:700;color:#16684b;letter-spacing:.06em;margin-bottom:14px;padding-bottom:8px;border-bottom:1px solid #ebeeec;}
.ed-topics{display:flex;flex-direction:column;gap:20px;}
.ed-topic{padding-bottom:18px;border-bottom:1px solid #f1f3f1;}
.ed-topic:last-child{padding-bottom:0;border-bottom:0;}
.ed-topic-meta{display:flex;align-items:center;gap:8px;font-size:12px;color:#848d88;margin-bottom:5px;}
.ed-idx{font-weight:700;color:#16684b;font-variant-numeric:tabular-nums;}
.ed-tag{color:#49554e;font-weight:600;}
.ed-topic h3{font-size:16.5px;font-weight:700;color:#141715;line-height:1.45;margin-bottom:7px;}
.ed-topic p{font-size:14px;color:#3a433e;line-height:1.75;}
.ed-note{margin-top:10px;padding:9px 12px;border-left:2px solid #16684b;background:#f7faf8;font-size:13px;color:#2c4036;line-height:1.6;}
.ed-who{margin-top:8px;font-size:12px;color:#89928d;}
.ed-hl-list{display:flex;flex-direction:column;gap:12px;}
.ed-hl{padding-bottom:12px;border-bottom:1px solid #f1f3f1;}
.ed-hl:last-child{padding-bottom:0;border-bottom:0;}
.ed-hl-head{display:flex;justify-content:space-between;gap:10px;align-items:baseline;flex-wrap:wrap;}
.ed-hl-head b{font-size:14.5px;color:#171a18;font-weight:600;}
.ed-hl-head span{font-size:12px;color:#8a928d;}
.ed-hl p{font-size:13.5px;color:#444d48;margin-top:4px;line-height:1.65;}
.ed-todos{padding-left:18px;font-size:13.5px;color:#333c37;display:flex;flex-direction:column;gap:6px;}

/* 2. 微信精选 (wechat-card · 400px) */
.dr-tpl-wx{width:400px;max-width:100%;background:#f2f2f2;border-radius:14px;overflow:hidden;border:1px solid #e2e2e2;}
.wx-bar{background:#f7f7f7;padding:15px 18px 13px;border-bottom:1px solid #e8e8e8;}
.wx-bar b{display:block;font-size:15.5px;color:#191919;font-weight:700;}
.wx-bar span{font-size:11.5px;color:#888;display:block;margin-top:2px;}
.wx-wrap{padding:12px 12px 16px;display:flex;flex-direction:column;gap:10px;}
.wx-card{background:#ffffff;border-radius:10px;padding:14px 15px;}
.wx-lead{border-left:3px solid #07c160;}
.wx-lead-tag{font-size:11.5px;font-weight:700;color:#07a055;margin-bottom:5px;}
.wx-lead h1{font-size:17px;line-height:1.42;color:#181818;font-weight:700;}
.wx-lead p{font-size:13px;color:#4b524e;margin-top:7px;line-height:1.68;}
.wx-sec-cap{font-size:12px;font-weight:600;color:#767676;padding:6px 4px 0;}
.wx-bubbles{display:flex;flex-direction:column;gap:9px;}
.wx-msg{display:flex;gap:8px;align-items:flex-start;}
.wx-ava{width:32px;height:32px;border-radius:5px;}
.wx-msg-body{flex:1;min-width:0;}
.wx-msg-head{display:flex;gap:6px;align-items:baseline;margin-bottom:2px;}
.wx-msg-head b{font-size:11.5px;color:#666;font-weight:600;}
.wx-msg-head span{font-size:10.5px;color:#9b9b9b;}
.wx-bubble{background:#ffffff;border-radius:3px 10px 10px 10px;padding:8px 11px;font-size:13px;color:#1a1a1a;line-height:1.55;}
.wx-card-meta{font-size:11.5px;color:#8a8a8a;margin-bottom:4px;}
.wx-card h3{font-size:14.5px;font-weight:700;color:#191919;line-height:1.45;}
.wx-card p{font-size:13px;color:#444;margin-top:5px;line-height:1.65;}
.wx-note{margin-top:8px;padding:7px 10px;background:#f5f8f6;border-radius:6px;font-size:12.5px;color:#22523a;}
.wx-line{padding:8px 0;border-bottom:1px solid #f2f2f2;}
.wx-line:first-child{padding-top:0;}
.wx-line:last-child{padding-bottom:0;border-bottom:0;}
.wx-line b{font-size:13.5px;color:#1a1a1a;display:block;}
.wx-line span{font-size:11px;color:#909090;display:block;margin-top:3px;}
.wx-foot{background:#f7f7f7;padding:12px 16px;}

/* 3. 晨报纸刊 (morning-paper · 410px) */
.dr-tpl-paper{width:410px;max-width:100%;background:#f7f4ec;color:#211e18;border:1px solid #dfd7c6;border-radius:6px;overflow:hidden;font-family:Georgia,"Source Han Serif SC","Noto Serif SC","Songti SC","STSong","FangSong","Microsoft YaHei UI","Microsoft YaHei",serif;}
.pp-mast{padding:20px 24px 12px;text-align:center;}
.pp-rule-double{border-top:3px double #2a251d;margin-bottom:9px;}
.pp-rule-thin{border-top:1px solid #2a251d;margin-top:9px;}
.pp-edition{display:flex;justify-content:space-between;font-size:11px;color:#6d6352;font-family:-apple-system,"Segoe UI Variable Text","Segoe UI","PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;}
.pp-name{font-size:23px;font-weight:900;letter-spacing:.08em;margin:9px 0 4px;color:#191611;}
.pp-stats{font-size:11.5px;color:#625848;font-family:-apple-system,"Segoe UI Variable Text","Segoe UI","PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;}
.pp-body{padding:16px 24px 24px;display:flex;flex-direction:column;gap:20px;}
.pp-lead h1{font-size:21px;line-height:1.36;font-weight:900;color:#181510;}
.pp-deck{font-size:13.5px;line-height:1.82;color:#393329;margin-top:10px;}
.pp-sec-t{font-size:13px;font-weight:800;letter-spacing:.14em;color:#211e18;border-top:1.5px solid #2a251d;border-bottom:1px solid #b8ae99;padding:5px 0;margin-bottom:12px;text-align:center;}
.pp-item{margin-bottom:14px;padding-bottom:12px;border-bottom:1px dashed #d3c9b4;}
.pp-item:last-child{margin-bottom:0;padding-bottom:0;border-bottom:0;}
.pp-item h3{font-size:15.5px;font-weight:800;color:#191611;line-height:1.45;}
.pp-byline{font-size:11px;color:#786d5b;margin:4px 0 6px;font-family:-apple-system,"Segoe UI Variable Text","Segoe UI","PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;}
.pp-item p{font-size:13.5px;line-height:1.76;color:#353027;}
.pp-note{margin-top:6px;font-weight:700;color:#514228;}
.pp-briefs{padding-left:18px;font-size:13px;line-height:1.75;display:flex;flex-direction:column;gap:7px;}
.dr-tpl-paper .dr-quote-item{border-left-color:#3b3224;background:transparent;}
.dr-tpl-paper .dr-res-item{background:#fbf9f3;border-color:#e2dac9;}
.dr-tpl-paper .dr-qa-item{border-bottom-color:#e2dac9;}
.pp-foot{border-top:1.5px solid #2a251d;color:#6c6250;font-family:-apple-system,"Segoe UI Variable Text","Segoe UI","PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;padding:13px 24px;}

/* 4. 静夜深色 (slate-brief · 420px · 克制炭灰暗色) */
.dr-tpl-slate{width:420px;max-width:100%;background:#131517;color:#e7ebee;border-radius:14px;overflow:hidden;border:1px solid #25292e;}
.sl-head{padding:24px 24px 18px;border-bottom:1px solid #23272c;}
.sl-top{display:flex;justify-content:space-between;font-size:11.5px;color:#8b959e;}
.sl-head h1{font-size:20px;line-height:1.4;font-weight:700;color:#f5f7f8;margin-top:12px;}
.sl-sum{font-size:13.5px;color:#aeb7bf;margin-top:10px;line-height:1.72;}
.sl-kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:16px;}
.sl-kpis div{background:#1b1e22;border:1px solid #262b31;border-radius:8px;padding:9px 8px;text-align:center;}
.sl-kpis b{display:block;font-size:16px;color:#f1f4f6;font-variant-numeric:tabular-nums;}
.sl-kpis span{display:block;font-size:10.5px;color:#7f8992;margin-top:2px;}
.sl-body{padding:14px 16px 18px;display:flex;flex-direction:column;gap:12px;}
.sl-card{background:#1a1d21;border:1px solid #252a30;border-radius:10px;padding:14px 16px;}
.sl-card-t{font-size:12px;font-weight:700;color:#52b788;letter-spacing:.04em;margin-bottom:11px;}
.sl-topic{padding-bottom:12px;margin-bottom:12px;border-bottom:1px solid #252a30;}
.sl-topic:last-child{padding-bottom:0;margin-bottom:0;border-bottom:0;}
.sl-tmeta{display:flex;gap:8px;font-size:11px;color:#808a93;margin-bottom:4px;}
.sl-topic h3{font-size:14.5px;color:#f2f5f7;font-weight:600;line-height:1.45;}
.sl-topic p{font-size:13px;color:#b2bbc3;margin-top:5px;line-height:1.68;}
.sl-note{margin-top:8px;padding:7px 10px;border-left:2px solid #46a87a;background:#15181b;font-size:12.5px;color:#9fd3b8;}
.sl-hl{padding-bottom:10px;margin-bottom:10px;border-bottom:1px solid #252a30;}
.sl-hl:last-child{padding-bottom:0;margin-bottom:0;border-bottom:0;}
.sl-hl b{font-size:13.5px;color:#f1f4f6;display:block;}
.sl-hl p{font-size:12.5px;color:#adb6be;margin-top:3px;}
.sl-hl span{font-size:11px;color:#78828b;display:block;margin-top:3px;}
.dr-tpl-slate .dr-qa-item{border-bottom-color:#262b31;}
.dr-tpl-slate .dr-qa-item b,.dr-tpl-slate .dr-res-title,.dr-tpl-slate .dr-mem-top b,.dr-tpl-slate .dr-quote-item p{color:#eef2f4;}
.dr-tpl-slate .dr-qa-item p,.dr-tpl-slate .dr-res-note,.dr-tpl-slate .dr-mem-info p{color:#a9b3bc;}
.dr-tpl-slate .dr-qa-tag.q{background:#29261f;color:#d6b272;}
.dr-tpl-slate .dr-qa-tag.a{background:#1c2d25;color:#5ec493;}
.dr-tpl-slate .dr-res-item{background:#15181b;border-color:#262b31;}
.dr-tpl-slate .dr-cat,.dr-tpl-slate .dr-role{background:#24292f;color:#9ea9b3;}
.dr-tpl-slate .dr-quote-item{border-left-color:#46a87a;}
.dr-tpl-slate .dr-quote-item footer b{color:#cfd6dc;}
.dr-tpl-slate .dr-ava{background:#262b31;color:#cbd3da;}
.dr-tpl-slate a{color:#66c99a;border-bottom-color:rgba(102,201,154,.35);}
.sl-foot{border-top-color:#23272c;color:#747e87;padding:13px 20px;}

/* 5. 宽屏总览 (desk-board · 1120px) */
.dr-tpl-desk{width:1120px;max-width:100%;background:#ffffff;border:1px solid #e4e7e4;border-radius:12px;overflow:hidden;}
.dk-head{padding:28px 34px 22px;border-bottom:1px solid #ebeeec;display:flex;justify-content:space-between;align-items:flex-end;gap:24px;flex-wrap:wrap;}
.dk-head-main{flex:1;min-width:340px;}
.dk-eyebrow{font-size:12.5px;font-weight:600;color:#16684b;}
.dk-head h1{font-size:24px;line-height:1.35;color:#131614;margin-top:6px;font-weight:800;}
.dk-head p{font-size:14px;color:#4b544f;margin-top:8px;line-height:1.72;max-width:680px;}
.dk-kpis{display:flex;gap:10px;flex-wrap:wrap;}
.dk-kpis div{background:#f7f9f8;border:1px solid #e7ece9;border-radius:8px;padding:10px 14px;min-width:102px;}
.dk-kpis b{display:block;font-size:18px;color:#151917;font-variant-numeric:tabular-nums;}
.dk-kpis span{font-size:11.5px;color:#7b847f;}
.dk-grid{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(300px,1fr);gap:28px;padding:26px 34px 32px;align-items:start;}
.dk-main,.dk-side{display:flex;flex-direction:column;gap:24px;min-width:0;}
.dk-panel{min-width:0;}
@media (max-width: 900px){.dk-grid{grid-template-columns:1fr;}}
`;

/* ── 公共静态 HTML 构建（内联头像 base64，同时服务 HTML / 2x PNG / 复制长图）── */

async function inlineAvatarsInNode(rootEl) {
  const imgs = Array.from(rootEl.querySelectorAll('img[data-dr-ava="1"]'));
  await Promise.all(imgs.map(async (img) => {
    const src = img.getAttribute('src') || '';
    if (!src || src.startsWith('data:')) return;
    try {
      const resp = await fetch(src);
      if (!resp.ok) { img.remove(); return; }
      const blob = await resp.blob();
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
      });
      img.setAttribute('src', String(dataUrl));
    } catch (e) {
      img.remove();
    }
  }));
}

function pageBgOf(templateId) {
  const tid = normalizeTemplateId(templateId);
  if (tid === 'slate-brief') return '#0c0e10';
  if (tid === 'morning-paper') return '#efeae0';
  if (tid === 'wechat-card') return '#eaeaea';
  return '#f2f3f1';
}

async function buildStaticDocument(report, templateId, renderedContainer) {
  const tid = normalizeTemplateId(templateId);
  const target = renderedContainer.querySelector('.dr-doc') || renderedContainer;
  const clone = target.cloneNode(true);
  await inlineAvatarsInNode(clone);

  const rect = target.getBoundingClientRect();
  const docW = Math.ceil(rect.width || target.scrollWidth || 640);
  const docH = Math.ceil(target.scrollHeight || rect.height || 900);
  const padX = 24;
  const padY = 24;
  // 对齐 Chrome headless 500px 最小视口宽度，保证窄版手机长图四边绝对居中对称
  const totalW = Math.max(500, docW + padX * 2);
  const totalH = docH + padY * 2;
  const bg = pageBgOf(tid);
  const title = `${report?.display || '群聊日报'} - ${report?.date_info?.date_label || ''}`;

  const html = stripLoneSurrogates(`<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>${esc(title)}</title>
<style>
html,body{margin:0;padding:0;width:100%;background:${bg};min-height:100vh;}
.export-wrap{width:100%;display:flex;justify-content:center;padding:${padY}px ${padX}px;box-sizing:border-box;}
${REPORT_STYLES}
</style>
</head>
<body>
<div class="export-wrap">${clone.outerHTML}</div>
</body>
</html>`);

  return { html, width: totalW, height: totalH, tid };
}

export async function exportStandaloneHtml(report, templateId, renderedContainer) {
  const { html, tid } = await buildStaticDocument(report, templateId, renderedContainer);
  const blob = new Blob([html], { type: 'text/html;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  const safeName = (report?.display || '群聊日报').replace(/[\\/:*?"<>|]/g, '_').slice(0, 32);
  a.href = url;
  a.download = `${safeName}_${report?.date_info?.date_key || 'daily'}_${tid}.html`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

/* ── 后端 Retina 2x PNG 长图保存（100% 绕开 WKWebView 安全报错）──────── */
export async function exportPngImage(report, templateId, renderedContainer) {
  const { html, width, height, tid } = await buildStaticDocument(report, templateId, renderedContainer);
  const res = await fetch('/api/daily/render-png', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ html, width, height, scale: 2 }),
  });
  if (!res.ok) {
    const j = await res.json().catch(() => ({}));
    throw new Error(j.error || `生成长图失败 (${res.status})`);
  }
  const pngBlob = await res.blob();
  const dlUrl = URL.createObjectURL(pngBlob);
  const a = document.createElement('a');
  const safeName = (report?.display || '群聊日报').replace(/[\\/:*?"<>|]/g, '_').slice(0, 32);
  a.href = dlUrl;
  a.download = `${safeName}_${report?.date_info?.date_key || 'daily'}_${tid}.png`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(dlUrl), 1500);
}

/* ── 一键拷贝 2x 高清长图到系统剪贴板（切回微信直接 ⌘V 粘贴发群）────── */
export async function copyPngImage(report, templateId, renderedContainer) {
  const { html, width, height } = await buildStaticDocument(report, templateId, renderedContainer);
  const res = await fetch('/api/daily/copy-image', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ html, width, height, scale: 2 }),
  });
  const j = await res.json().catch(() => ({}));
  if (!res.ok || !j.ok) {
    throw new Error(j.error || `复制长图失败 (${res.status})`);
  }
  return j;
}
