/* 内置 AI 助手页（Vue 3 全局构建，零构建链）
 *
 * 功能模块：
 *   1. 多引擎中心：自动识别本机 Claude Code / Codex / Antigravity / OpenCode / Ollama，
 *      一键扫描导入 ModelBar 与 CC Switch 配置，以及自定义 API 管理与测试；
 *   2. 联系人聊天深度分析（流式 Markdown 输出 + 快捷指令 + 多轮追问）；
 *   3. 联系人结构化人物档案生成、展示、编辑与按需导出 SKILL.md；
 *   4. 风格回复建议（按我的风格拟 3 条回复）与角色模拟微信对话。
 */

const { fetchJSON, copyText, esc, toast } = window.SX;

// ── 微信官方小黄脸（复用后端 /api/chat/faces 与 /api/chat/face，共 146 个官方 PNG）──
const WX_FACE_TOKEN_RE = /\[[^\[\]\n]{1,20}\]/g;
let _wxFaceSet = new Set();
let _wxFaceList = [];

// 常用高频表情置顶，方便在模拟对话面板中一键点选
const HOT_WX_FACES = [
  '旺柴', '捂脸', '破涕为笑', '奸笑', '呲牙', '偷笑', '微笑', '害羞',
  '吃瓜', '裂开', '苦涩', '叹气', '让我看看', '666', '好的', '社会社会',
  '加油', '玫瑰', '爱心', '拥抱', '抱拳', '强', 'OK', '翻白眼',
  '无语', '流泪', '大哭', '委屈', '疑问', '调皮', '嘿哈', '机智',
];

/** 将已做 HTML 转义的文本中的 [旺柴] 等微信官方表情替换为高清小黄脸图 */
function replaceWxFaces(escapedText) {
  if (!_wxFaceSet.size || !escapedText) return escapedText;
  return String(escapedText).replace(WX_FACE_TOKEN_RE, (tok) => {
    const name = tok.slice(1, -1);
    if (!_wxFaceSet.has(name)) return tok;
    return `<img class="wx-face" alt="${tok}" title="${tok}" loading="lazy"` +
      ` src="/api/chat/face?name=${encodeURIComponent(name)}">`;
  });
}

/** 纯文本（如微信模拟聊天气泡、短标签）转义后渲染微信官方小黄脸 */
function renderWxPlainText(text) {
  return replaceWxFaces(esc(text || ''));
}

/** 安全校验链接协议，仅允许 http/https，防 XSS */
function safeLinkHref(url) {
  const s = String(url || '').trim();
  return /^https?:\/\/[^\s"'<>]+$/i.test(s) ? s : '';
}

/** 行内 Markdown 渲染：代码、加粗、斜体、删除线、安全链接与微信官方小黄脸 */
function renderInline(line) {
  const codeSpans = [];
  let s = String(line || '').replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSpans.length;
    codeSpans.push(`<code>${esc(code)}</code>`);
    return `@@INLINECODE_${idx}@@`;
  });
  s = esc(s);
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, href) => {
    const ok = safeLinkHref(href);
    return ok
      ? `<a href="${esc(ok)}" target="_blank" rel="noreferrer">${label}</a>`
      : label;
  });
  s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
  s = replaceWxFaces(s);
  s = s.replace(/@@INLINECODE_(\d+)@@/g, (_, i) => codeSpans[Number(i)] || '');
  return s;
}

/** 切分 Markdown 表格行单元格（支持转义 \| 与省略首尾竖线） */
function splitTableRow(line) {
  let s = String(line || '').trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
  const cells = [];
  let cur = '';
  for (let i = 0; i < s.length; i++) {
    if (s[i] === '\\' && s[i + 1] === '|') {
      cur += '|';
      i++;
    } else if (s[i] === '|') {
      cells.push(cur.trim());
      cur = '';
    } else {
      cur += s[i];
    }
  }
  cells.push(cur.trim());
  return cells;
}

/** 判断是否为 GFM 表格分隔行（如 |---|---| 或 | :--- | ---: |） */
function parseTableAligns(line) {
  const t = String(line || '').trim();
  if (!t.includes('|') || !t.includes('-')) return null;
  const cells = splitTableRow(t);
  if (!cells.length) return null;
  const aligns = [];
  for (const c of cells) {
    if (!/^:?-{2,}:?$/.test(c)) return null;
    if (c.startsWith(':') && c.endsWith(':')) aligns.push('center');
    else if (c.endsWith(':')) aligns.push('right');
    else aligns.push('left');
  }
  return aligns;
}

/** 完整安全的 Markdown 转 HTML 渲染器（支持表格、代码块、多行引用、列表、任务项与行内格式） */
function renderMarkdown(src) {
  const raw = String(src || '').replace(/\r\n/g, '\n');
  if (!raw.trim()) return '';

  // 1. 先摘出围栏代码块占位，避免内部语法被误解析
  const codeBlocks = [];
  const withPlaceholders = raw.replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
    const idx = codeBlocks.length;
    const cls = lang ? ` class="lang-${esc(lang)}"` : '';
    codeBlocks.push(`<pre><code${cls}>${esc(code.replace(/\n$/, ''))}</code></pre>`);
    return `\n@@CODEBLOCK_${idx}@@\n`;
  });

  const lines = withPlaceholders.split('\n');
  const html = [];
  let inUl = false;
  let inOl = false;
  let quoteBuf = [];

  const closeLists = () => {
    if (inUl) { html.push('</ul>'); inUl = false; }
    if (inOl) { html.push('</ol>'); inOl = false; }
  };
  const flushQuote = () => {
    if (!quoteBuf.length) return;
    html.push(`<blockquote>${quoteBuf.map(renderInline).join('<br>')}</blockquote>`);
    quoteBuf = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const t = line.trim();

    if (!t) {
      closeLists();
      flushQuote();
      continue;
    }

    const cb = t.match(/^@@CODEBLOCK_(\d+)@@$/);
    if (cb) {
      closeLists();
      flushQuote();
      html.push(codeBlocks[Number(cb[1])] || '');
      continue;
    }

    // GFM 表格检测：当前行含 | 且下一行（允许偶发 1 个空行）为分隔行
    if (t.includes('|')) {
      let sepIdx = i + 1;
      if (sepIdx < lines.length && !lines[sepIdx].trim() && sepIdx + 1 < lines.length) {
        sepIdx += 1;
      }
      const aligns = sepIdx < lines.length ? parseTableAligns(lines[sepIdx]) : null;
      if (aligns) {
        closeLists();
        flushQuote();
        const headers = splitTableRow(t);
        const colCount = Math.max(headers.length, aligns.length);
        const alignAt = (c) => aligns[c] || 'left';
        const thead = '<thead><tr>' + Array.from({ length: colCount }, (_, c) =>
          `<th style="text-align:${alignAt(c)}">${renderInline(headers[c] || '')}</th>`
        ).join('') + '</tr></thead>';

        const bodyRows = [];
        let j = sepIdx + 1;
        while (j < lines.length) {
          const rowText = lines[j].trim();
          if (!rowText) {
            // 若下一行依然是表格数据行，容错跳过偶发空行
            if (j + 1 < lines.length && lines[j + 1].trim().includes('|') && !parseTableAligns(lines[j + 1])) {
              j++;
              continue;
            }
            break;
          }
          if (!rowText.includes('|')) break;
          const cells = splitTableRow(rowText);
          bodyRows.push('<tr>' + Array.from({ length: colCount }, (_, c) =>
            `<td style="text-align:${alignAt(c)}">${renderInline(cells[c] || '')}</td>`
          ).join('') + '</tr>');
          j++;
        }
        const tbody = bodyRows.length ? `<tbody>${bodyRows.join('')}</tbody>` : '';
        html.push(`<div class="ai-table-wrap"><table>${thead}${tbody}</table></div>`);
        i = j - 1;
        continue;
      }
    }

    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(t)) {
      closeLists();
      flushQuote();
      html.push('<hr>');
      continue;
    }

    const hm = t.match(/^(#{1,4})\s+(.+)$/);
    if (hm) {
      closeLists();
      flushQuote();
      const lv = hm[1].length;
      html.push(`<h${lv}>${renderInline(hm[2])}</h${lv}>`);
      continue;
    }

    const bq = t.match(/^>\s?(.*)$/);
    if (bq) {
      closeLists();
      quoteBuf.push(bq[1]);
      continue;
    }
    flushQuote();

    const task = line.match(/^\s*[-*•]\s+\[([ xX])\]\s+(.+)$/);
    if (task) {
      if (inOl) { html.push('</ol>'); inOl = false; }
      if (!inUl) { html.push('<ul class="ai-task-list">'); inUl = true; }
      const checked = task[1].toLowerCase() === 'x';
      html.push(`<li><span class="ai-task-box${checked ? ' done' : ''}">${checked ? '✓' : ''}</span><span>${renderInline(task[2])}</span></li>`);
      continue;
    }

    const ul = line.match(/^\s*[-*•]\s+(.+)$/);
    if (ul) {
      if (inOl) { html.push('</ol>'); inOl = false; }
      if (!inUl) { html.push('<ul>'); inUl = true; }
      html.push(`<li>${renderInline(ul[1])}</li>`);
      continue;
    }

    const ol = line.match(/^\s*\d+[.、]\s+(.+)$/);
    if (ol) {
      if (inUl) { html.push('</ul>'); inUl = false; }
      if (!inOl) { html.push('<ol>'); inOl = true; }
      html.push(`<li>${renderInline(ol[1])}</li>`);
      continue;
    }

    closeLists();
    html.push(`<p>${renderInline(t)}</p>`);
  }

  closeLists();
  flushQuote();
  return html.join('');
}

/** 通用 SSE 流式读取器（支持 AbortController 中止） */
async function readSSE(url, payload, handlers, signal) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  });
  if (!res.ok) {
    let msg = `请求失败 (HTTP ${res.status})`;
    try {
      const j = await res.json();
      if (j && j.error) msg = j.error;
    } catch (e) { /* 忽略 */ }
    throw new Error(msg);
  }
  if (!res.body) throw new Error('浏览器不支持流式响应');

  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const dispatchFrame = (frame) => {
    let evt = 'message';
    const dataLines = [];
    for (const ln of frame.split('\n')) {
      if (ln.startsWith('event:')) evt = ln.slice(6).trim();
      else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trim());
    }
    if (!dataLines.length) return;
    let data = {};
    try {
      data = JSON.parse(dataLines.join('\n'));
    } catch (e) {
      return;
    }
    if (handlers[evt]) handlers[evt](data);
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
    let sep;
    while ((sep = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, sep).trim();
      buffer = buffer.slice(sep + 2);
      if (frame) dispatchFrame(frame);
    }
  }
  if (buffer.trim()) dispatchFrame(buffer.trim());
}

/** 自带安全裁剪内联样式的头像组件（彻底杜绝图片溢出） */
const AiAva = {
  name: 'ai-ava',
  props: {
    account: { type: String, default: '' },
    username: { type: String, default: '' },
    display: { type: String, default: '' },
    size: { type: Number, default: 36 },
  },
  data() {
    return { imgOk: true };
  },
  watch: {
    username() { this.imgOk = true; },
  },
  computed: {
    initial() {
      return String(this.display || this.username || '?').trim().slice(0, 1).toUpperCase() || '?';
    },
    src() {
      if (!this.account || !this.username) return '';
      return `/api/chat/avatar?account=${encodeURIComponent(this.account)}&username=${encodeURIComponent(this.username)}`;
    },
    boxStyle() {
      const px = `${this.size}px`;
      const r = this.size >= 48 ? '12px' : '8px';
      return {
        width: px, height: px, minWidth: px, maxWidth: px,
        borderRadius: r, flex: 'none', overflow: 'hidden', position: 'relative',
        display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
        background: 'var(--card-alt)', color: 'var(--muted)',
        border: '1px solid var(--line-soft)',
        fontSize: `${Math.max(11, Math.round(this.size * 0.38))}px`,
        fontWeight: '700',
      };
    },
  },
  template: `
    <span :style="boxStyle">
      <span>{{ initial }}</span>
      <img v-if="imgOk && src" :src="src" alt="" loading="lazy"
           style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block"
           @error="imgOk = false">
    </span>`,
};

const ANALYZE_PRESETS = [
  {
    icon: '🧭',
    title: '深度分析我俩的聊天内容',
    desc: '梳理关系温度、核心高频话题、双方互动节奏与相处模式',
    prompt: '请帮我深度分析一下我俩的聊天内容：包括我们关系的整体温度与定位、最常聊的核心话题、双方在沟通中的角色与主动程度，以及你观察到的有趣细节。',
  },
  {
    icon: '🗓️',
    title: '最近这段时间聊了什么',
    desc: '快速回顾近期重点事项、情绪线索和还没落地的约定',
    prompt: '帮我梳理一下我们最近这段时间聊了哪些重点事情，按主题总结，顺便提醒我有没有提到过但还没兑现的约定或计划。',
  },
  {
    icon: '💬',
    title: 'TA 的说话习惯与情绪变化',
    desc: '客观洞察对方态度走势、表达习惯与在意的事情',
    prompt: '基于我们的聊天记录，客观分析一下 TA 的表达习惯、情绪变化趋势，以及 TA 平时最在意或最容易聊开心的话题是什么。',
  },
  {
    icon: '✨',
    title: '提炼重要回忆与高光瞬间',
    desc: '把散落在聊天里的温暖片段与共同经历整理成回忆录',
    prompt: '帮我从这些聊天记录里挑出最值得记住的共同经历、温暖对话或好笑瞬间，按时间脉络整理一份简短的回忆清单。',
  },
];

const TONE_OPTIONS = [
  { key: 'natural', label: '日常自然' },
  { key: 'funny', label: '轻松幽默' },
  { key: 'warm', label: '真诚走心' },
  { key: 'polite', label: '礼貌得体' },
  { key: 'brief', label: '简短秒回' },
];

const SELF_QA_PRESETS = [
  '我这几年心态和关注点最大的变化是什么？',
  '我在人际关系里最看重什么、容易忽略什么？',
  '私聊、群聊和朋友圈里的我，最大的反差在哪里？',
  '基于我的真实记录，给我三条坦诚的个人成长建议',
];

let _app = null;
let _abort = null;
let _docClick = null;

function createPageComponent() {
  return {
    components: { 'ai-ava': AiAva },
    data() {
      return {
        account: '',
        state: {
          active_id: '',
          active_model: '',
          clis: [],
          providers: [],
          sources: { modelbar: false, cc_switch: false },
        },
        activeId: '',
        activeModel: '',

        sessions: [],
        sessionsLoading: false,
        contactQuery: '',
        contactFilter: 'all', // all | profiled | dm | group
        contactsHidden: localStorage.getItem('siwx-ai-contacts-hidden') === '1',
        viewMode: 'contact',  // contact | self（我的全量数字档案）
        selected: null,

        selfOverview: null,
        selfProfile: null,
        selfVersions: [],
        selfViewingVersionId: '',
        selfMeMarkdown: '',
        selfGenerating: false,
        selfGenMetaText: '',
        selfStreamText: '',
        selfEditing: false,
        selfEditForm: {},
        selfQaPresets: SELF_QA_PRESETS,
        selfQaMessages: [],
        selfQaInput: '',
        meMdModalOpen: false,

        rangeKey: 'all',
        includeSns: true,
        preview: null,
        previewLoading: false,

        profilesList: [],
        profile: null,
        skillMarkdown: '',
        profileGenerating: false,
        profileStreamText: '',
        profileEditing: false,
        editForm: {},

        activeTab: 'analyze', // analyze | profile | style
        analyzePresets: ANALYZE_PRESETS,
        analyzeMessages: [],
        analyzeInput: '',

        styleMode: 'draft_reply', // draft_reply | roleplay
        toneOptions: TONE_OPTIONS,
        styleTone: 'natural',
        styleInput: '',
        draftHistory: [],
        roleplayMessages: [],

        // 微信官方小黄脸支持与快捷表情面板
        wxFacesLoaded: 0,
        wxFaceList: [],
        facePickerOpen: false,
        facePickerAll: false,

        streaming: false,

        configModal: { open: false, tab: 'local' },
        importSource: 'modelbar',
        importScanning: false,
        importScan: null,
        importSelected: [],
        importing: false,

        testingId: '',
        testResults: {},

        manualForm: {
          open: false,
          id: '',
          name: '',
          protocol: 'openai-chat',
          base_url: '',
          api_key: '',
          model: '',
          modelsText: '',
        },

        skillModalOpen: false,
      };
    },
    computed: {
      availableClis() {
        return (this.state.clis || []).filter(c => c.available);
      },
      selfMeDisplay() {
        return (this.selfOverview && this.selfOverview.me_display)
          || (this.selfProfile && this.selfProfile.me_display)
          || '我';
      },
      selfNewMsgCount() {
        return Number((this.selfOverview && this.selfOverview.live_stats && this.selfOverview.live_stats.new_messages_since_last) || 0);
      },
      activeEngineObj() {
        const cli = (this.state.clis || []).find(c => c.id === this.activeId);
        if (cli && cli.available) return cli;
        return (this.state.providers || []).find(p => p.id === this.activeId) || null;
      },
      activeEngineLabel() {
        return (this.activeEngineObj && this.activeEngineObj.name) || 'AI 助手';
      },
      pickerFaces() {
        const all = this.wxFaceList || [];
        if (!all.length) return [];
        if (this.facePickerAll) return all;
        const hot = HOT_WX_FACES.filter(n => _wxFaceSet.has(n));
        return hot.length ? hot : all.slice(0, 32);
      },
      currentModels() {
        const obj = this.activeEngineObj;
        return (obj && Array.isArray(obj.models)) ? obj.models : [];
      },
      profileMap() {
        const m = {};
        for (const p of this.profilesList) m[p.username] = p;
        return m;
      },
      filteredSessions() {
        const q = (this.contactQuery || '').toLowerCase();
        const pm = this.profileMap;
        return this.sessions.filter(s => {
          // 默认过滤系统公众号，避免把常用好友挤下去（搜索时依然能搜到）
          if (!q && s.is_official && !pm[s.username]) return false;
          if (this.contactFilter === 'profiled' && !pm[s.username]) return false;
          if (this.contactFilter === 'dm' && s.is_group) return false;
          if (this.contactFilter === 'group' && !s.is_group) return false;
          if (!q) return true;
          return `${s.display || ''} ${s.username || ''}`.toLowerCase().includes(q);
        }).slice(0, 260);
      },
    },
    methods: {
      renderMd(src) {
        // 读取响应式计数器，确保小黄脸名单加载就绪后自动重绘全部 Markdown 文本
        void this.wxFacesLoaded;
        return renderMarkdown(src);
      },
      renderWxText(src) {
        void this.wxFacesLoaded;
        return renderWxPlainText(src);
      },
      faceUrl(name) {
        return `/api/chat/face?name=${encodeURIComponent(name)}`;
      },
      async loadWxFaces() {
        if (_wxFaceList.length) {
          this.wxFaceList = _wxFaceList.slice();
          this.wxFacesLoaded = _wxFaceSet.size;
          return;
        }
        try {
          const d = await fetchJSON('/api/chat/faces');
          const names = Array.isArray(d && d.names) ? d.names : [];
          _wxFaceList = names;
          _wxFaceSet = new Set(names);
          this.wxFaceList = names;
          this.wxFacesLoaded = _wxFaceSet.size;
        } catch (e) {
          // 加载失败时静默保持纯文本，不影响其他功能
        }
      },
      toggleFacePicker() {
        this.facePickerOpen = !this.facePickerOpen;
      },
      insertFaceToStyle(name) {
        const token = `[${name}]`;
        const box = this.$refs.styleTextarea;
        const cur = String(this.styleInput || '');
        if (box && typeof box.selectionStart === 'number') {
          const start = box.selectionStart;
          const end = box.selectionEnd ?? start;
          this.styleInput = cur.slice(0, start) + token + cur.slice(end);
          this.$nextTick(() => {
            try {
              box.focus();
              const pos = start + token.length;
              box.setSelectionRange(pos, pos);
            } catch (e) { /* 忽略 */ }
          });
        } else {
          this.styleInput = cur + token;
        }
      },
      toggleContactsSidebar() {
        this.contactsHidden = !this.contactsHidden;
        localStorage.setItem('siwx-ai-contacts-hidden', this.contactsHidden ? '1' : '0');
      },
      protoLabel(p) {
        return {
          'openai-chat': 'OpenAI Chat',
          'openai-responses': 'OpenAI Responses',
          anthropic: 'Anthropic',
        }[p] || p || 'OpenAI';
      },
      formatDateTime(ts) {
        if (!ts) return '';
        const d = new Date(ts * 1000);
        const pad = n => String(n).padStart(2, '0');
        return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
      },
      scrollToBottom(refName) {
        this.$nextTick(() => {
          const box = this.$refs[refName];
          if (box) box.scrollTop = box.scrollHeight;
        });
      },

      async loadState(forceRefresh = false) {
        try {
          const q = forceRefresh ? '?refresh=1' : '';
          const st = await fetchJSON(`/api/ai/state${q}`);
          this.state = st;
          this.activeId = st.active_id || '';
          this.activeModel = st.active_model || '';
          if (!this.activeModel && this.currentModels.length) {
            this.activeModel = this.currentModels[0];
          }
        } catch (e) {
          toast(`加载 AI 引擎状态失败：${e.message}`, true);
        }
      },

      async onEngineChange() {
        const obj = this.activeEngineObj;
        const model = (obj && (obj.model || (obj.models && obj.models[0]))) || '';
        this.activeModel = model;
        await this.activateEngine(this.activeId, this.activeModel, true);
      },

      async onModelChange() {
        if (!this.activeId) return;
        await this.activateEngine(this.activeId, this.activeModel, true);
      },

      async activateEngine(id, model = '', silent = false) {
        try {
          const st = await fetchJSON('/api/ai/active', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ active_id: id, active_model: model || '' }),
          });
          this.state = st;
          this.activeId = st.active_id || id;
          this.activeModel = st.active_model || model || '';
          if (!silent) toast('已切换默认 AI 引擎');
        } catch (e) {
          toast(`切换引擎失败：${e.message}`, true);
        }
      },

      async loadContactsAndProfiles() {
        if (!this.account) return;
        this.sessionsLoading = true;
        try {
          const [sessRes, profRes] = await Promise.all([
            fetchJSON(`/api/chat/sessions?account=${encodeURIComponent(this.account)}`),
            fetchJSON(`/api/ai/profiles?account=${encodeURIComponent(this.account)}`).catch(() => ({ profiles: [] })),
          ]);
          const list = Array.isArray(sessRes.sessions) ? sessRes.sessions : [];
          // 优先把未折叠、非公众号的好友排在最前
          list.sort((a, b) => {
            const rankA = (a.is_official ? 2 : (a.is_folded ? 1 : 0));
            const rankB = (b.is_official ? 2 : (b.is_folded ? 1 : 0));
            if (rankA !== rankB) return rankA - rankB;
            return (b.last_time || 0) - (a.last_time || 0);
          });
          this.sessions = list;
          this.profilesList = Array.isArray(profRes.profiles) ? profRes.profiles : [];

          // 检查是否从「聊天查看」页带着特定好友跳转过来
          let preset = null;
          try {
            const raw = sessionStorage.getItem('siwx-ai-preset');
            if (raw) {
              preset = JSON.parse(raw);
              sessionStorage.removeItem('siwx-ai-preset');
            }
          } catch (e) { /* 忽略 */ }

          if (preset && preset.chat) {
            const hit = this.sessions.find(s => s.username === preset.chat);
            if (hit) {
              await this.selectContact(hit);
              return;
            }
          }
          if (!this.selected && this.filteredSessions.length) {
            await this.selectContact(this.filteredSessions[0]);
          }
        } catch (e) {
          toast(`读取联系人列表失败：${e.message}`, true);
        } finally {
          this.sessionsLoading = false;
        }
      },

      async selectContact(s) {
        if (this.streaming) this.stopStream();
        this.viewMode = 'contact';
        this.selected = s;
        this.analyzeMessages = [];
        this.draftHistory = [];
        this.roleplayMessages = [];
        this.profileEditing = false;
        this.profileGenerating = false;
        this.profileStreamText = '';
        await this.refreshPreview();
      },

      /* ── 我的全量数字档案（加载 / 生成 / 增量更新 / 历史快照 / 追问 / 导出）── */
      async loadSelfOverview() {
        if (!this.account) return;
        try {
          const d = await fetchJSON(`/api/ai/self/overview?account=${encodeURIComponent(this.account)}`);
          this.selfOverview = d;
          if (!this.selfViewingVersionId) {
            this.selfProfile = d.profile || null;
            this.selfMeMarkdown = d.me_markdown || '';
          }
          this.selfVersions = Array.isArray(d.versions) ? d.versions : [];
        } catch (e) { /* 静默允许首次无统计 */ }
      },

      async openSelfArchive() {
        if (this.streaming) this.stopStream();
        this.viewMode = 'self';
        this.selfEditing = false;
        await this.loadSelfOverview();
      },

      async switchSelfVersion() {
        if (!this.account) return;
        if (!this.selfViewingVersionId) {
          this.selfProfile = (this.selfOverview && this.selfOverview.profile) || null;
          this.selfMeMarkdown = (this.selfOverview && this.selfOverview.me_markdown) || '';
          return;
        }
        try {
          const q = new URLSearchParams({ account: this.account, version_id: this.selfViewingVersionId });
          const d = await fetchJSON(`/api/ai/self/version?${q}`);
          this.selfProfile = d.profile;
          this.selfMeMarkdown = d.me_markdown || '';
        } catch (e) {
          toast(`读取历史快照失败：${e.message}`, true);
        }
      },

      async generateSelfProfile(mode = 'full') {
        if (!this.account || this.streaming) return;
        if (!this.activeId) {
          toast('请先在右上角「引擎与导入」选择本机 Agent 或导入 API 渠道', true);
          this.openConfigModal('local');
          return;
        }
        this.selfEditing = false;
        this.selfViewingVersionId = '';
        this.selfGenerating = true;
        this.selfStreamText = '';
        this.selfGenMetaText = mode === 'incremental'
          ? '正在扫描上次建档后的新增聊天与朋友圈，进行增量融合更新…'
          : '正在全库统计所有年份聊天记录、核心社交圈与朋友圈，撰写个人数字档案…';
        this.streaming = true;
        _abort = new AbortController();
        try {
          await readSSE('/api/ai/self/generate', {
            account: this.account,
            mode,
            engine_id: this.activeId,
            model: this.activeModel,
          }, {
            meta: (d) => {
              const label = d.mode === 'incremental' ? '增量融合' : '全量提炼';
              this.selfGenMetaText = `${label} · 已汇总 ${d.years_span || '全库'} ${Number(d.total_messages || 0).toLocaleString()} 条消息 + ${d.my_sns_count || 0} 条朋友圈 + ${d.friends_sampled || 0} 位核心好友`;
            },
            delta: (d) => {
              this.selfStreamText += d.text || '';
            },
            profile: (d) => {
              this.selfProfile = d.profile;
              this.selfVersions = d.versions || [];
              this.selfMeMarkdown = d.me_markdown || '';
              if (this.selfOverview) {
                this.selfOverview.has_profile = true;
                this.selfOverview.profile = d.profile;
                this.selfOverview.me_markdown = d.me_markdown || '';
                if (this.selfOverview.live_stats) this.selfOverview.live_stats.new_messages_since_last = 0;
              }
              toast(mode === 'incremental' ? '我的总档案已完成增量更新（旧版已留存快照）' : '我的全量个人数字档案已生成');
            },
            error: (d) => {
              toast(d.message || '个人总档案生成失败', true);
            },
          }, _abort.signal);
        } catch (e) {
          if (e.name !== 'AbortError') toast(`生成失败：${e.message}`, true);
        } finally {
          this.selfGenerating = false;
          this.streaming = false;
          _abort = null;
        }
      },

      startSelfEdit() {
        if (!this.selfProfile) return;
        const m = this.selfProfile.three_mirrors || {};
        this.selfEditForm = {
          headline: this.selfProfile.headline || '',
          archetypesText: (this.selfProfile.archetypes || []).join('、'),
          bio: this.selfProfile.bio || '',
          private_chat: m.private_chat || '',
          group_chat: m.group_chat || '',
          moments: m.moments || '',
          recent_changes: this.selfProfile.recent_changes || '',
          me_md_prompt: this.selfProfile.me_md_prompt || '',
        };
        this.selfEditing = true;
      },

      async saveSelfEdit() {
        if (!this.account || !this.selfProfile) return;
        try {
          const payload = Object.assign({}, this.selfProfile, {
            account: this.account,
            headline: this.selfEditForm.headline,
            archetypes: this.selfEditForm.archetypesText,
            bio: this.selfEditForm.bio,
            three_mirrors: {
              private_chat: this.selfEditForm.private_chat,
              group_chat: this.selfEditForm.group_chat,
              moments: this.selfEditForm.moments,
            },
            recent_changes: this.selfEditForm.recent_changes,
            me_md_prompt: this.selfEditForm.me_md_prompt,
          });
          const res = await fetchJSON('/api/ai/self', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          this.selfProfile = res.profile;
          this.selfMeMarkdown = res.me_markdown || '';
          if (this.selfOverview) {
            this.selfOverview.profile = res.profile;
            this.selfOverview.me_markdown = res.me_markdown || '';
          }
          this.selfEditing = false;
          toast('我的总档案修改已保存');
        } catch (e) {
          toast(`保存失败：${e.message}`, true);
        }
      },

      jumpToFriend(username, display) {
        const hit = this.sessions.find(s => s.username === username || (display && s.display === display));
        if (hit) {
          this.selectContact(hit);
          this.activeTab = 'analyze';
        } else {
          toast(`未在会话列表中找到「${display || username}」`, true);
        }
      },

      openMeMdModal() {
        if (!this.selfMeMarkdown) {
          toast('请先生成个人总档案', true);
          return;
        }
        this.meMdModalOpen = true;
      },

      exportSelfFile(fmt) {
        if (!this.account || !this.selfProfile) return;
        const q = new URLSearchParams({
          account: this.account,
          format: fmt === 'md' ? 'md' : 'html',
        });
        if (this.selfViewingVersionId) q.set('version_id', this.selfViewingVersionId);
        const a = document.createElement('a');
        a.href = `/api/ai/self/export?${q}`;
        a.download = '';
        document.body.appendChild(a);
        a.click();
        a.remove();
      },

      async sendSelfQa(customPrompt) {
        const text = (customPrompt || this.selfQaInput || '').trim();
        if (!text || !this.selfProfile || this.streaming) return;
        if (!this.activeId) {
          toast('请先选择本机 Agent 或导入 API 渠道', true);
          this.openConfigModal('local');
          return;
        }
        if (!customPrompt) this.selfQaInput = '';

        const history = this.selfQaMessages
          .filter(m => !m.error && m.content)
          .map(m => ({ role: m.role, content: m.content }));
        this.selfQaMessages.push({ role: 'user', content: text });
        const aiMsg = Vue.reactive({
          role: 'assistant',
          content: '',
          streaming: true,
          error: '',
          engine: this.activeEngineLabel,
          model: this.activeModel,
        });
        this.selfQaMessages.push(aiMsg);
        this.scrollToBottom('selfScroll');

        this.streaming = true;
        _abort = new AbortController();
        try {
          await readSSE('/api/ai/self/qa', {
            account: this.account,
            prompt: text,
            history,
            engine_id: this.activeId,
            model: this.activeModel,
          }, {
            meta: (d) => {
              aiMsg.engine = d.engine || aiMsg.engine;
              aiMsg.model = d.model || aiMsg.model;
            },
            delta: (d) => {
              aiMsg.content += d.text || '';
              this.scrollToBottom('selfScroll');
            },
            error: (d) => { aiMsg.error = d.message || '回答失败'; },
          }, _abort.signal);
        } catch (e) {
          if (e.name !== 'AbortError') aiMsg.error = e.message || String(e);
        } finally {
          aiMsg.streaming = false;
          this.streaming = false;
          _abort = null;
          this.scrollToBottom('selfScroll');
        }
      },

      async refreshPreview() {
        if (!this.account || !this.selected) return;
        this.previewLoading = true;
        try {
          const q = new URLSearchParams({
            account: this.account,
            chat: this.selected.username,
            range: this.rangeKey,
            include_sns: this.includeSns ? '1' : '0',
          });
          const data = await fetchJSON(`/api/ai/context/preview?${q}`);
          this.preview = data;
          this.profile = data.profile || null;
          this.skillMarkdown = data.skill_markdown || '';
        } catch (e) {
          this.preview = null;
          toast(`加载联系人统计失败：${e.message}`, true);
        } finally {
          this.previewLoading = false;
        }
      },

      async reloadProfilesList() {
        if (!this.account) return;
        try {
          const d = await fetchJSON(`/api/ai/profiles?account=${encodeURIComponent(this.account)}`);
          this.profilesList = d.profiles || [];
        } catch (e) { /* 忽略 */ }
      },

      stopStream() {
        if (_abort) {
          _abort.abort();
          _abort = null;
        }
        this.streaming = false;
        this.profileGenerating = false;
        this.selfGenerating = false;
      },

      clearAnalyze() {
        if (this.streaming) this.stopStream();
        this.analyzeMessages = [];
      },

      async sendAnalyze(customPrompt) {
        const text = (customPrompt || this.analyzeInput || '').trim();
        if (!text || !this.selected || this.streaming) return;
        if (!this.activeId) {
          toast('请先在右上角「引擎与导入」选择或导入一个 AI 引擎', true);
          this.openConfigModal('local');
          return;
        }
        if (!customPrompt) this.analyzeInput = '';

        const history = this.analyzeMessages
          .filter(m => !m.error && m.content)
          .map(m => ({ role: m.role, content: m.content }));

        this.analyzeMessages.push({ role: 'user', content: text });
        const aiMsg = Vue.reactive({
          role: 'assistant',
          content: '',
          streaming: true,
          error: '',
          engine: this.activeEngineLabel,
          model: this.activeModel,
          metaText: '',
        });
        this.analyzeMessages.push(aiMsg);
        this.scrollToBottom('analyzeScroll');

        this.streaming = true;
        _abort = new AbortController();
        try {
          await readSSE('/api/ai/chat', {
            account: this.account,
            chat: this.selected.username,
            mode: 'analyze',
            prompt: text,
            range: this.rangeKey,
            include_sns: this.includeSns,
            history,
            engine_id: this.activeId,
            model: this.activeModel,
          }, {
            meta: (d) => {
              aiMsg.engine = d.engine || aiMsg.engine;
              aiMsg.model = d.model || aiMsg.model;
              const snsPart = d.sns_count ? ` + ${d.sns_count} 条朋友圈` : '';
              aiMsg.metaText = `已参考 ${d.sampled}/${d.total} 条聊天${snsPart}`;
            },
            delta: (d) => {
              aiMsg.content += d.text || '';
              this.scrollToBottom('analyzeScroll');
            },
            error: (d) => {
              aiMsg.error = d.message || '生成失败';
            },
          }, _abort.signal);
        } catch (e) {
          if (e.name !== 'AbortError') aiMsg.error = e.message || String(e);
        } finally {
          aiMsg.streaming = false;
          this.streaming = false;
          _abort = null;
          this.scrollToBottom('analyzeScroll');
        }
      },

      async generateProfile() {
        if (!this.selected || this.streaming) return;
        if (!this.activeId) {
          toast('请先选择本机 Agent 或导入 API 渠道', true);
          this.openConfigModal('local');
          return;
        }
        this.profileEditing = false;
        this.profileGenerating = true;
        this.profileStreamText = '';
        this.streaming = true;
        _abort = new AbortController();
        try {
          await readSSE('/api/ai/profile/generate', {
            account: this.account,
            chat: this.selected.username,
            range: this.rangeKey,
            include_sns: this.includeSns,
            engine_id: this.activeId,
            model: this.activeModel,
          }, {
            delta: (d) => {
              this.profileStreamText += d.text || '';
            },
            profile: (d) => {
              this.profile = d.profile;
              this.skillMarkdown = d.skill_markdown || '';
              toast(`已为「${this.selected.display}」生成人物档案与风格 Skill`);
              this.reloadProfilesList();
            },
            error: (d) => {
              toast(d.message || '人物档案生成失败', true);
            },
          }, _abort.signal);
        } catch (e) {
          if (e.name !== 'AbortError') toast(`建档失败：${e.message}`, true);
        } finally {
          this.profileGenerating = false;
          this.streaming = false;
          _abort = null;
        }
      },

      startProfileEdit() {
        if (!this.profile) return;
        this.editForm = {
          relation: this.profile.relation || '',
          nicknames: this.profile.nicknames || '',
          identity_home: this.profile.identity_home || '',
          family_friends: this.profile.family_friends || '',
          summary: this.profile.summary || '',
          speaking_style: this.profile.speaking_style || '',
          my_style_with_them: this.profile.my_style_with_them || '',
          how_we_get_along: this.profile.how_we_get_along || '',
          catchphrasesText: (this.profile.catchphrases || []).join('、'),
          interestsText: (this.profile.interests || []).join('、'),
          dislikesText: (this.profile.dislikes_taboos || []).join('、'),
          health_recent: this.profile.health_recent || '',
          active_hours: this.profile.active_hours || '',
          communication_tips: this.profile.communication_tips || '',
          memoriesText: (this.profile.key_memories || []).join('\n'),
          skill_prompt: this.profile.skill_prompt || '',
        };
        this.profileEditing = true;
      },

      async saveProfileEdit() {
        if (!this.selected) return;
        try {
          const payload = {
            account: this.account,
            username: this.selected.username,
            display: this.selected.display,
            relation: this.editForm.relation,
            nicknames: this.editForm.nicknames,
            identity_home: this.editForm.identity_home,
            family_friends: this.editForm.family_friends,
            summary: this.editForm.summary,
            speaking_style: this.editForm.speaking_style,
            my_style_with_them: this.editForm.my_style_with_them,
            how_we_get_along: this.editForm.how_we_get_along,
            catchphrases: this.editForm.catchphrasesText,
            interests: this.editForm.interestsText,
            dislikes_taboos: this.editForm.dislikesText,
            health_recent: this.editForm.health_recent,
            active_hours: this.editForm.active_hours,
            communication_tips: this.editForm.communication_tips,
            key_memories: this.editForm.memoriesText,
            skill_prompt: this.editForm.skill_prompt,
          };
          const res = await fetchJSON('/api/ai/profile', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          this.profile = res.profile;
          this.skillMarkdown = res.skill_markdown || '';
          this.profileEditing = false;
          toast('人物档案与风格规则已保存');
          this.reloadProfilesList();
        } catch (e) {
          toast(`保存失败：${e.message}`, true);
        }
      },

      async toggleAllowAiRef() {
        if (!this.selected || !this.profile) return;
        const next = this.profile.allow_ai_ref === false;
        try {
          const res = await fetchJSON('/api/ai/profile', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              account: this.account,
              username: this.selected.username,
              allow_ai_ref: next,
            }),
          });
          this.profile = res.profile;
          this.skillMarkdown = res.skill_markdown || '';
          toast(next ? '已开启该联系人的 AI 档案引用' : '已关闭 AI 引用（仅你自己可见）');
        } catch (e) {
          toast(`更新失败：${e.message}`, true);
        }
      },

      async setPrivateNoteStatus(idx, status) {
        if (!this.selected || !this.profile) return;
        const notes = (this.profile.private_notes || []).map(x => Object.assign({}, x));
        if (!notes[idx]) return;
        notes[idx].status = status;
        try {
          const res = await fetchJSON('/api/ai/profile', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              account: this.account,
              username: this.selected.username,
              private_notes: notes,
            }),
          });
          this.profile = res.profile;
          toast(status === 'shared' ? '已授权 AI 引用该条记忆' : '已设为「只给我看」');
        } catch (e) {
          toast(`操作失败：${e.message}`, true);
        }
      },

      async removePrivateNote(idx) {
        if (!this.selected || !this.profile) return;
        const notes = (this.profile.private_notes || []).slice();
        notes.splice(idx, 1);
        try {
          const res = await fetchJSON('/api/ai/profile', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              account: this.account,
              username: this.selected.username,
              private_notes: notes,
            }),
          });
          this.profile = res.profile;
          toast('已删除该条隐私记忆');
        } catch (e) {
          toast(`删除失败：${e.message}`, true);
        }
      },

      jumpQuoteToChat(quoteText) {
        if (!this.selected || !quoteText) return;
        // 截取核心短片段传给聊天页搜索定位，避免标点差异导致搜索不中
        const clean = String(quoteText).replace(/^[“"「『]+|[”"」』]+$/g, '').trim().slice(0, 24);
        sessionStorage.setItem('siwx-chat-jump', JSON.stringify({
          account: this.account,
          chat: this.selected.username,
          q: clean,
        }));
        location.hash = '#/chat';
      },

      async deleteProfile() {
        if (!this.selected) return;
        if (!window.confirm(`确认删除「${this.selected.display}」的人物档案与风格规则？`)) return;
        try {
          const q = new URLSearchParams({ account: this.account, chat: this.selected.username });
          await fetchJSON(`/api/ai/profile?${q}`, { method: 'DELETE' });
          this.profile = null;
          this.skillMarkdown = '';
          toast('档案已删除');
          this.reloadProfilesList();
        } catch (e) {
          toast(`删除失败：${e.message}`, true);
        }
      },

      async sendStyle() {
        const text = (this.styleInput || '').trim();
        if (!text || !this.selected || this.streaming) return;
        if (!this.activeId) {
          toast('请先选择本机 Agent 或导入 API 渠道', true);
          this.openConfigModal('local');
          return;
        }
        this.styleInput = '';
        this.facePickerOpen = false;

        if (this.styleMode === 'draft_reply') {
          const toneObj = this.toneOptions.find(t => t.key === this.styleTone) || this.toneOptions[0];
          const item = Vue.reactive({
            incoming: text,
            toneLabel: toneObj.label,
            reply: '',
            streaming: true,
            error: '',
          });
          this.draftHistory.push(item);
          this.scrollToBottom('draftScroll');

          this.streaming = true;
          _abort = new AbortController();
          try {
            await readSSE('/api/ai/chat', {
              account: this.account,
              chat: this.selected.username,
              mode: 'draft_reply',
              tone: this.styleTone,
              prompt: text,
              range: this.rangeKey,
              include_sns: this.includeSns,
              engine_id: this.activeId,
              model: this.activeModel,
            }, {
              delta: (d) => {
                item.reply += d.text || '';
                this.scrollToBottom('draftScroll');
              },
              error: (d) => { item.error = d.message || '生成失败'; },
            }, _abort.signal);
          } catch (e) {
            if (e.name !== 'AbortError') item.error = e.message || String(e);
          } finally {
            item.streaming = false;
            this.streaming = false;
            _abort = null;
            this.scrollToBottom('draftScroll');
          }
          return;
        }

        // 模拟 TA 对话模式
        const history = this.roleplayMessages
          .filter(m => !m.error && m.content)
          .map(m => ({ role: m.role, content: m.content }));
        this.roleplayMessages.push({ role: 'user', content: text });
        const replyMsg = Vue.reactive({ role: 'assistant', content: '', streaming: true, error: '' });
        this.roleplayMessages.push(replyMsg);
        this.scrollToBottom('roleplayScroll');

        this.streaming = true;
        _abort = new AbortController();
        try {
          await readSSE('/api/ai/chat', {
            account: this.account,
            chat: this.selected.username,
            mode: 'roleplay',
            prompt: text,
            range: this.rangeKey,
            include_sns: this.includeSns,
            history,
            engine_id: this.activeId,
            model: this.activeModel,
          }, {
            delta: (d) => {
              replyMsg.content += d.text || '';
              this.scrollToBottom('roleplayScroll');
            },
            error: (d) => { replyMsg.error = d.message || '生成失败'; },
          }, _abort.signal);
        } catch (e) {
          if (e.name !== 'AbortError') replyMsg.error = e.message || String(e);
        } finally {
          replyMsg.streaming = false;
          this.streaming = false;
          _abort = null;
          this.scrollToBottom('roleplayScroll');
        }
      },

      /* ── 配置弹窗与一键导入 ── */
      openConfigModal(tab = 'local') {
        this.configModal.open = true;
        this.switchConfigTab(tab);
      },
      switchConfigTab(tab) {
        this.configModal.tab = tab;
        if (tab === 'import') {
          const defSrc = this.state.sources.modelbar ? 'modelbar' : 'cc-switch';
          this.scanSource(this.importSource || defSrc);
        }
      },
      async scanSource(src) {
        this.importSource = src;
        this.importScanning = true;
        this.importScan = null;
        this.importSelected = [];
        try {
          const res = await fetchJSON(`/api/ai/import/scan?source=${encodeURIComponent(src)}`);
          this.importScan = res;
          // 默认勾选已激活或前几个带密钥的条目，用户也可一键全选
          const items = res.items || [];
          const cur = items.filter(x => x.is_current).map(x => x.source_ref);
          this.importSelected = cur.length ? cur : items.map(x => x.source_ref);
        } catch (e) {
          toast(`扫描失败：${e.message}`, true);
        } finally {
          this.importScanning = false;
        }
      },
      toggleImportRef(ref) {
        const idx = this.importSelected.indexOf(ref);
        if (idx >= 0) this.importSelected.splice(idx, 1);
        else this.importSelected.push(ref);
      },
      toggleAllImport() {
        if (!this.importScan) return;
        const all = (this.importScan.items || []).map(x => x.source_ref);
        this.importSelected = this.importSelected.length === all.length ? [] : all;
      },
      async applyImport() {
        if (!this.importSelected.length || this.importing) return;
        this.importing = true;
        try {
          const res = await fetchJSON('/api/ai/import/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              source: this.importSource,
              source_refs: this.importSelected,
            }),
          });
          if (res.state) {
            this.state = res.state;
            this.activeId = res.state.active_id || this.activeId;
            this.activeModel = res.state.active_model || this.activeModel;
          }
          toast(`导入完成：新增 ${res.added} 个，更新 ${res.updated} 个渠道`);
          this.configModal.tab = 'api';
        } catch (e) {
          toast(`导入失败：${e.message}`, true);
        } finally {
          this.importing = false;
        }
      },

      async testEngine(engineId, model = '') {
        this.testingId = engineId;
        try {
          const res = await fetchJSON('/api/ai/test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ engine_id: engineId, model: model || '' }),
          });
          this.testResults[engineId] = res;
        } catch (e) {
          this.testResults[engineId] = { ok: false, detail: e.message || String(e) };
        } finally {
          this.testingId = '';
        }
      },

      openNewManualForm() {
        this.manualForm = {
          open: true,
          id: '',
          name: '',
          protocol: 'openai-chat',
          base_url: '',
          api_key: '',
          model: '',
          modelsText: '',
        };
      },
      editManualProvider(p) {
        this.manualForm = {
          open: true,
          id: p.id,
          name: p.name,
          protocol: p.protocol || 'openai-chat',
          base_url: p.base_url || '',
          api_key: '',
          model: p.model || '',
          modelsText: (p.models || []).join(', '),
        };
      },
      async saveManualProvider() {
        try {
          const res = await fetchJSON('/api/ai/providers', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              id: this.manualForm.id,
              name: this.manualForm.name,
              protocol: this.manualForm.protocol,
              base_url: this.manualForm.base_url,
              api_key: this.manualForm.api_key,
              model: this.manualForm.model,
              models: this.manualForm.modelsText,
              activate: !this.manualForm.id,
            }),
          });
          this.state = res.state;
          this.activeId = res.state.active_id || this.activeId;
          this.activeModel = res.state.active_model || this.activeModel;
          this.manualForm.open = false;
          toast('API 渠道已保存');
        } catch (e) {
          toast(`保存失败：${e.message}`, true);
        }
      },
      async deleteProvider(pid) {
        if (!window.confirm('确认删除该 API 渠道？')) return;
        try {
          const res = await fetchJSON(`/api/ai/providers/${encodeURIComponent(pid)}`, { method: 'DELETE' });
          this.state = res.state;
          this.activeId = res.state.active_id || '';
          this.activeModel = res.state.active_model || '';
          toast('渠道已删除');
        } catch (e) {
          toast(`删除失败：${e.message}`, true);
        }
      },

      /* ── 按需导出 SKILL.md ── */
      openSkillDrawer() {
        if (!this.skillMarkdown) {
          toast('请先生成人物档案后再导出 SKILL.md', true);
          return;
        }
        this.skillModalOpen = true;
      },
      copyMarkdown(text) {
        copyText(text || '').then(ok => toast(ok ? '已复制到剪贴板' : '复制失败'));
      },
      downloadSkillMd() {
        if (!this.skillMarkdown) return;
        const name = ((this.selected && this.selected.display) || 'contact').replace(/[\\/:*?"<>|]/g, '_');
        const blob = new Blob([this.skillMarkdown], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `${name}_SKILL.md`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      },
    },
    async mounted() {
      this.account = (window.SX && window.SX.getAccount && window.SX.getAccount()) || '';
      _docClick = (ev) => {
        if (!this.facePickerOpen) return;
        if (ev.target && ev.target.closest && ev.target.closest('.ai-face-wrap')) return;
        this.facePickerOpen = false;
      };
      document.addEventListener('click', _docClick);
      await Promise.all([
        this.loadWxFaces(),
        this.loadState(false),
        this.loadSelfOverview(),
        this.loadContactsAndProfiles(),
      ]);
    },
  };
}

export async function init(view) {
  destroy();
  const root = view.querySelector('.ai-shell');
  if (!root) return;
  _app = Vue.createApp(createPageComponent());
  _app.mount(root);
}

export function destroy() {
  if (_docClick) {
    document.removeEventListener('click', _docClick);
    _docClick = null;
  }
  if (_abort) {
    _abort.abort();
    _abort = null;
  }
  if (_app) {
    try { _app.unmount(); } catch (e) { /* 忽略 */ }
    _app = null;
  }
}
