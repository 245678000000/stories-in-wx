/* 云端同步中心（Vue 3 全局构建，零构建链）
 *
 * 能力：
 *   - Google Drive / OneDrive / Dropbox 浏览器一键 OAuth 登录授权；
 *   - 123 云盘 WebDAV / Alist (百度·夸克) / 坚果云 / Cloudflare R2 / S3 直连；
 *   - 自动发现本机 iCloud / OneDrive / Dropbox / Google Drive 桌面同步文件夹；
 *   - 可选本地 AES-256-GCM 加密全量聊天库 + 一键推送多云盘 + 实时进度日志。
 */

const { fetchJSON, toast } = window.SX;

let _app = null;
let _pollTimer = null;

function createCloudComponent() {
  return {
    data() {
      return {
        state: {
          rclone: { installed: false, path: '', version: '' },
          system_proxy: '',
          local_clouds: [],
          sizes: {
            self_profile_bytes: 0,
            friend_profiles_bytes: 0,
            exports_bytes: 0,
            output_db_bytes: 0,
          },
          targets: [],
          options: {
            sync_self_profile: true,
            sync_friend_profiles: true,
            sync_exports: true,
            sync_encrypted_db: false,
            sync_mode: 'copy',
            use_system_proxy: true,
            custom_proxy: '',
          },
          history: [],
        },
        options: {
          sync_self_profile: true,
          sync_friend_profiles: true,
          sync_exports: true,
          sync_encrypted_db: false,
          sync_mode: 'copy',
          use_system_proxy: true,
          custom_proxy: '',
        },
        auth: { status: 'idle', provider: '', name: '', auth_url: '', message: '', target: null },
        sync: {
          running: false,
          progress: 0,
          stage: '',
          logs: [],
          finished_at: 0,
          ok: false,
          error: '',
        },
        dbPassword: '',
        rightTab: 'logs',
        testingId: '',
        testResults: {},

        addModal: { open: false, tab: 'oauth' },
        savingTarget: false,
        oauthForm: { provider: 'drive', name: 'Google Drive', remote_dir: '微信记忆备份' },

        protoType: 'webdav',
        webdavPreset: '123',
        s3Preset: '',
        webdavForm: {
          name: '123 云盘',
          url: 'https://webdav.123pan.cn/webdav',
          user: '',
          password: '',
          vendor: 'other',
          remote_dir: '微信记忆备份',
        },
        s3Form: {
          name: 'Cloudflare R2',
          s3_provider: 'Cloudflare',
          endpoint: '',
          bucket: '',
          access_key_id: '',
          secret_access_key: '',
          region: 'auto',
          remote_dir: '微信记忆备份',
        },
        localForm: { name: '', local_path: '' },
      };
    },
    computed: {
      enabledTargetsCount() {
        return (this.state.targets || []).filter(t => t.enabled).length;
      },
      activeProxyText() {
        if ((this.options.custom_proxy || '').trim()) return this.options.custom_proxy.trim();
        if (this.options.use_system_proxy && this.state.system_proxy) return this.state.system_proxy;
        return '';
      },
      localCloudSummary() {
        const list = this.state.local_clouds || [];
        if (!list.length) return '任意本机同步目录';
        return list.map(x => x.label.split(' ')[0]).slice(0, 3).join(' / ');
      },
    },
    methods: {
      fmtBytes(n) {
        const v = Number(n || 0);
        if (v < 1024) return `${v} B`;
        if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
        if (v < 1024 ** 3) return `${(v / (1024 * 1024)).toFixed(1)} MB`;
        return `${(v / (1024 ** 3)).toFixed(2)} GB`;
      },
      formatTime(ts) {
        if (!ts) return '';
        const d = new Date(ts * 1000);
        const p = x => String(x).padStart(2, '0');
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
      },
      providerEmoji(p) {
        return {
          drive: '🌐',
          gdrive_local: '🌐',
          onedrive: '☁️',
          onedrive_local: '☁️',
          dropbox: '📦',
          dropbox_local: '📦',
          icloud: '🍎',
          webdav: '🔗',
          s3: '⚡',
        }[p] || '📁';
      },
      providerTone(p) {
        if (p === 'drive' || p === 'gdrive_local') return '';
        if (p === 'onedrive' || p === 'onedrive_local' || p === 'dropbox' || p === 'icloud') return 'blue';
        return 'amber';
      },
      providerLabel(p) {
        return {
          drive: 'Google Drive',
          gdrive_local: 'Google Drive 本地',
          onedrive: 'OneDrive',
          onedrive_local: 'OneDrive 本地',
          dropbox: 'Dropbox',
          dropbox_local: 'Dropbox 本地',
          icloud: 'iCloud 云盘',
          webdav: 'WebDAV',
          s3: 'S3 / R2',
          local_cloud: '本机目录',
        }[p] || p;
      },

      async loadState(syncOptions = true) {
        try {
          const st = await fetchJSON('/api/cloud/state');
          const prevAuth = this.auth.status;
          this.state = st;
          if (syncOptions && st.options) {
            this.options = Object.assign({}, this.options, st.options);
          }
          if (st.auth) this.auth = st.auth;
          if (st.sync) this.sync = st.sync;

          // 如果浏览器 OAuth 刚刚完成，自动关闭弹窗并庆贺提示
          if (prevAuth === 'waiting' && this.auth.status === 'ok') {
            toast(this.auth.message || '云盘连接成功！');
            this.addModal.open = false;
            await fetchJSON('/api/cloud/oauth/cancel', { method: 'POST' }).catch(() => {});
          }
          this.scrollLogs();
          this.ensurePolling();
        } catch (e) {
          toast(`读取云同步状态失败：${e.message}`, true);
        }
      },

      ensurePolling() {
        const need = this.sync.running || this.auth.status === 'waiting';
        if (need && !_pollTimer) {
          _pollTimer = setInterval(() => this.loadState(false), 1100);
        } else if (!need && _pollTimer) {
          clearInterval(_pollTimer);
          _pollTimer = null;
        }
      },

      scrollLogs() {
        this.$nextTick(() => {
          const el = this.$refs.logBox;
          if (el) el.scrollTop = el.scrollHeight;
        });
      },

      async saveOptions() {
        try {
          await fetchJSON('/api/cloud/options', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(this.options),
          });
        } catch (e) {
          toast(`保存设置失败：${e.message}`, true);
        }
      },

      openAddModal(tab = 'oauth') {
        this.addModal.open = true;
        this.addModal.tab = tab;
      },
      closeAddModal() {
        this.addModal.open = false;
      },
      quickConnectDrive() {
        this.selectOAuthProvider('drive', 'Google Drive');
        this.openAddModal('oauth');
      },
      selectOAuthProvider(prov, label) {
        this.oauthForm.provider = prov;
        this.oauthForm.name = label;
      },

      async startOAuth() {
        try {
          const res = await fetchJSON('/api/cloud/oauth/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(this.oauthForm),
          });
          this.auth = res;
          this.ensurePolling();
        } catch (e) {
          toast(e.message || '启动登录失败', true);
        }
      },
      async cancelOAuth() {
        await fetchJSON('/api/cloud/oauth/cancel', { method: 'POST' }).catch(() => {});
        this.auth = { status: 'idle', provider: '', name: '', auth_url: '', message: '', target: null };
        this.ensurePolling();
      },

      applyProtoPreset(key) {
        if (key === '123') {
          this.protoType = 'webdav';
          this.webdavPreset = '123';
          this.s3Preset = '';
          this.webdavForm.name = '123 云盘';
          this.webdavForm.url = 'https://webdav.123pan.cn/webdav';
          this.webdavForm.vendor = 'other';
        } else if (key === 'alist') {
          this.protoType = 'webdav';
          this.webdavPreset = 'alist';
          this.s3Preset = '';
          this.webdavForm.name = 'Alist 网盘 (百度/夸克)';
          this.webdavForm.url = 'http://127.0.0.1:5244/dav';
          this.webdavForm.vendor = 'other';
        } else if (key === 'jianguoyun') {
          this.protoType = 'webdav';
          this.webdavPreset = 'jianguoyun';
          this.s3Preset = '';
          this.webdavForm.name = '坚果云';
          this.webdavForm.url = 'https://dav.jianguoyun.com/dav/';
          this.webdavForm.vendor = 'other';
        } else if (key === 'r2') {
          this.protoType = 's3';
          this.s3Preset = 'r2';
          this.webdavPreset = '';
          this.s3Form.name = 'Cloudflare R2';
          this.s3Form.s3_provider = 'Cloudflare';
          this.s3Form.region = 'auto';
        } else if (key === 'oss') {
          this.protoType = 's3';
          this.s3Preset = 'oss';
          this.webdavPreset = '';
          this.s3Form.name = '阿里云 OSS';
          this.s3Form.s3_provider = 'Alibaba';
          this.s3Form.region = 'oss-cn-hangzhou';
        }
      },

      async saveProtocolTarget() {
        this.savingTarget = true;
        try {
          const url = this.protoType === 'webdav' ? '/api/cloud/targets/webdav' : '/api/cloud/targets/s3';
          const body = this.protoType === 'webdav' ? this.webdavForm : this.s3Form;
          const res = await fetchJSON(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          if (res.state) this.state = res.state;
          this.addModal.open = false;
          toast(`已添加云盘：${res.target.name}`);
        } catch (e) {
          toast(`添加失败：${e.message}`, true);
        } finally {
          this.savingTarget = false;
        }
      },

      async quickAddLocal(lc) {
        try {
          const res = await fetchJSON('/api/cloud/targets/local', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              name: lc.label,
              local_path: lc.path,
              provider: lc.provider,
            }),
          });
          if (res.state) this.state = res.state;
          this.addModal.open = false;
          toast(`已绑定本机云盘：${lc.label}`);
        } catch (e) {
          toast(`绑定失败：${e.message}`, true);
        }
      },

      async saveCustomLocal() {
        this.savingTarget = true;
        try {
          const res = await fetchJSON('/api/cloud/targets/local', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(this.localForm),
          });
          if (res.state) this.state = res.state;
          this.addModal.open = false;
          toast(`已绑定本地目录：${res.target.name}`);
        } catch (e) {
          toast(`添加失败：${e.message}`, true);
        } finally {
          this.savingTarget = false;
        }
      },

      async toggleTarget(t) {
        try {
          const res = await fetchJSON(`/api/cloud/targets/${encodeURIComponent(t.id)}/toggle`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: !t.enabled }),
          });
          if (res.state) this.state = res.state;
        } catch (e) {
          toast(`切换失败：${e.message}`, true);
        }
      },

      async testTarget(tid) {
        this.testingId = tid;
        try {
          const res = await fetchJSON(`/api/cloud/targets/${encodeURIComponent(tid)}/test`, { method: 'POST' });
          this.testResults[tid] = res;
        } catch (e) {
          this.testResults[tid] = { ok: false, detail: e.message || String(e) };
        } finally {
          this.testingId = '';
        }
      },

      async deleteTarget(t) {
        if (!window.confirm(`确认移除云盘「${t.name}」？（不会删除云端已备份的文件）`)) return;
        try {
          const res = await fetchJSON(`/api/cloud/targets/${encodeURIComponent(t.id)}`, { method: 'DELETE' });
          if (res.state) this.state = res.state;
          toast('已移除云盘目标');
        } catch (e) {
          toast(`移除失败：${e.message}`, true);
        }
      },

      async startSync(targetIds = null) {
        if (this.options.sync_encrypted_db && (this.dbPassword || '').length < 8) {
          toast('已开启加密全量库同步，请先在下方输入至少 8 位本地加密密码', true);
          return;
        }
        this.rightTab = 'logs';
        try {
          const res = await fetchJSON('/api/cloud/sync/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              target_ids: targetIds,
              db_password: this.dbPassword || '',
            }),
          });
          this.sync = res;
          this.ensurePolling();
        } catch (e) {
          toast(`启动同步失败：${e.message}`, true);
        }
      },

      async cancelSync() {
        await fetchJSON('/api/cloud/sync/cancel', { method: 'POST' }).catch(() => {});
        toast('正在中止同步任务…');
      },
    },
    mounted() {
      this.loadState(true);
    },
  };
}

export async function init(view) {
  destroy();
  const root = view.querySelector('.cl-page');
  if (!root) return;
  _app = Vue.createApp(createCloudComponent());
  _app.mount(root);
}

export function destroy() {
  if (_pollTimer) {
    clearInterval(_pollTimer);
    _pollTimer = null;
  }
  if (_app) {
    try { _app.unmount(); } catch (e) { /* 忽略 */ }
    _app = null;
  }
}
