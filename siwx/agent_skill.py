"""Agent Reader Skill 生成、本机检测与跨平台一键安装引擎。

为外部本地 AI Agent（Claude Code / Codex / OpenClaw / Antigravity / 其他 Agent）
生成标准 SKILL.md，让 Agent 直接通过本机只读 HTTP API（默认 http://127.0.0.1:18799）
读取已解密的微信联系人、群聊、聊天记录、群成员、朋友圈与 AI 群聊日报。

安全红线：
1. base_url 强制限制为本机回环地址（127.0.0.1 / localhost），绝不对外暴露；
2. 写入路径严格锁定在各 Agent 官方用户目录（Path.home() 下的白名单子路径）；
3. 聊天数据仅在用户授权且本地服务运行时提供，绝不经 API 自动上传外部服务器。
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import siwx
from siwx import paths as _paths

SKILL_NAME = "stories-in-wx-reader"
SKILL_TITLE = "Stories in WX Reader"
DEFAULT_BASE_URL = "http://127.0.0.1:18799"

# 支持的本机目标 Agent 清单（跨 macOS / Windows 均落在用户主目录）
AGENT_TARGETS: list[dict[str, Any]] = [
    {
        "id": "claude",
        "name": "Claude Code",
        "short": "Claude Code",
        "detect_dirs": [".claude"],
        "skill_rel": ".claude/skills/stories-in-wx-reader/SKILL.md",
        "can_install": True,
        "hint": "写入 ~/.claude/skills/stories-in-wx-reader/SKILL.md，Claude Code 自动发现",
    },
    {
        "id": "codex",
        "name": "Codex",
        "short": "Codex",
        "detect_dirs": [".codex"],
        "skill_rel": ".codex/skills/stories-in-wx-reader/SKILL.md",
        "can_install": True,
        "hint": "写入 ~/.codex/skills/stories-in-wx-reader/SKILL.md，Codex 自动加载",
    },
    {
        "id": "openclaw",
        "name": "OpenClaw",
        "short": "OpenClaw",
        "detect_dirs": [".openclaw"],
        "skill_rel": ".openclaw/skills/stories-in-wx-reader/SKILL.md",
        "can_install": True,
        "hint": "写入 ~/.openclaw/skills/stories-in-wx-reader/SKILL.md，OpenClaw 立即可用",
    },
    {
        "id": "antigravity",
        "name": "Antigravity",
        "short": "Antigravity",
        "detect_dirs": [".agents", ".gemini/antigravity"],
        "skill_rel": ".agents/skills/stories-in-wx-reader/SKILL.md",
        "can_install": True,
        "hint": "写入 ~/.agents/skills/stories-in-wx-reader/SKILL.md，Antigravity 自动加载",
    },
    {
        "id": "other",
        "name": "其他 Agent",
        "short": "其他 Agent",
        "detect_dirs": [],
        "skill_rel": "",
        "can_install": False,
        "hint": "复制安装指令粘贴到任意支持 SKILL.md / HTTP 工具的本地 Agent",
    },
]

_TARGET_MAP = {t["id"]: t for t in AGENT_TARGETS}


def normalize_base_url(base_url: str | None = None) -> str:
    """规范化并校验本地服务地址，仅允许本机回环地址。"""
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_BASE_URL
    try:
        u = urlsplit(raw)
        host = (u.hostname or "").lower()
        scheme = (u.scheme or "http").lower()
        if scheme not in ("http", "https"):
            return DEFAULT_BASE_URL
        if host not in ("127.0.0.1", "localhost", "::1"):
            return DEFAULT_BASE_URL
        port = f":{u.port}" if u.port else ""
        return f"{scheme}://{host}{port}"
    except Exception:
        return DEFAULT_BASE_URL


def skill_version() -> str:
    return str(getattr(siwx, "__version__", "5.9.0"))


def _read_installed_version(skill_file: Path) -> str:
    try:
        head = skill_file.read_text(encoding="utf-8", errors="ignore")[:800]
    except OSError:
        return ""
    m = re.search(r"^\s*version:\s*[\"']?([0-9]+\.[0-9]+\.[0-9]+[^\s\"']*)", head, re.M)
    return m.group(1).strip() if m else ""


def render_skill_markdown(base_url: str | None = None) -> str:
    """生成可直接供 Claude Code / Codex / OpenClaw / Antigravity 加载的 SKILL.md。"""
    url = normalize_base_url(base_url)
    ver = skill_version()
    return f"""---
name: {SKILL_NAME}
description: 通过本地 HTTP API 只读访问 Stories in WX（微信记忆）已解密的微信联系人、群聊、聊天记录、群成员、全库搜索、朋友圈、收藏与 AI 群聊日报。当用户要求查询微信聊天记录、搜索某句话、查群成员或生成/读取群聊日报时使用此技能。
version: "{ver}"
---

# Stories in WX Reader（微信记忆本地只读接口）

本 Skill 让本地 AI Agent 在用户授权且本地服务运行时，通过本机只读 HTTP API 访问已解密的微信本地数据。

- **本地服务地址**：`{url}`
- **数据边界**：所有数据仅在 `127.0.0.1` 本地回环提供，**绝不经由此 API 上传到任何第三方服务器**。
- **使用原则**：始终优先只读查询；未获用户明确要求时，不得外发或公开聊天隐私内容。

## 第一步：健康检查与获取账号

每次开始前先确认本地服务在线并拿到已解密账号 `account`（`wxid`）：

```bash
curl -sS "{url}/api/status"
```

从返回 JSON 的 `decrypted` 列表中取出目标账号名（例如 `wxid_xxx`），后续接口都需要传入 `account=<wxid>`。

## 核心只读接口速查

### 1. 会话与联系人列表
获取全部好友与群聊（含显示名、是否群聊、最近预览与时间戳）：
```bash
curl -sS "{url}/api/chat/sessions?account=<ACCOUNT>"
```

### 2. 读取指定会话聊天记录
- `chat`：会话 `username`（群聊形如 `xxx@chatroom`）
- `limit`：返回条数（建议 50~200）
- `q` / `kind` / `sender`：可选关键词、类型（`text`/`image`/`voice`/`link`/`record`）与群发言人筛选
```bash
curl -sS "{url}/api/chat/messages?account=<ACCOUNT>&chat=<CHAT>&limit=80"
```

### 3. 全库跨会话搜索（含离线语音转写文本）
```bash
curl -sS -G "{url}/api/chat/search" \\
  --data-urlencode "account=<ACCOUNT>" \\
  --data-urlencode "q=<关键词>" \\
  --data-urlencode "limit=50"
```

### 4. 查询群聊成员名单与发言统计
```bash
curl -sS "{url}/api/chat/members?account=<ACCOUNT>&chat=<GROUP_CHAT>"
```

### 5. AI 群聊日报（列出群 / 查看历史日报 / 触发生成）
- 列出可生成日报的活跃群聊：
  ```bash
  curl -sS "{url}/api/daily/groups?account=<ACCOUNT>"
  ```
- 查看历史群聊日报列表（可传 `chat` 过滤）：
  ```bash
  curl -sS "{url}/api/daily/reports?account=<ACCOUNT>&limit=20"
  ```
- 读取单篇日报完整内容：
  ```bash
  curl -sS "{url}/api/daily/reports/<REPORT_ID>?account=<ACCOUNT>"
  ```
- 触发生成新的 AI 群聊日报（`range_mode` 支持 `today` / `yesterday` / `7d` / `custom`，`template_id` 支持 `editorial` / `wechat-card` / `morning-paper` / `slate-brief` / `desk-board`）：
  ```bash
  curl -sS -X POST "{url}/api/daily/generate" \\
    -H "Content-Type: application/json" \\
    -d '{{"account":"<ACCOUNT>","chat":"<GROUP_CHAT>","range_mode":"today","template_id":"editorial"}}'
  ```

### 6. 朋友圈与防撤回记录
- 朋友圈时间线：`GET {url}/api/sns/timeline?account=<ACCOUNT>&limit=20`
- 防撤回留痕：`GET {url}/api/chat/revokes?account=<ACCOUNT>&limit=50`

## 工作流建议
1. 用户只说群名或联系人昵称时，先调 `/api/chat/sessions` 模糊匹配出精确 `username`。
2. 查「谁说过某件事」优先用 `/api/chat/search`，命中后再按时间戳调 `/api/chat/messages` 拉上下文。
3. 回答用户时直接用联系人备注/昵称，不要把原始 `wxid` 或 `@chatroom` 刷屏展示。
"""


def _target_skill_path(target_id: str) -> Path:
    t = _TARGET_MAP.get(target_id)
    if not t or not t["can_install"] or not t["skill_rel"]:
        raise ValueError(f"不支持自动安装的目标 Agent: {target_id}")
    return Path.home() / t["skill_rel"]


def build_install_prompt(target_id: str, base_url: str | None = None) -> str:
    """生成可一键粘贴给目标 Agent 的安装与验证指令。"""
    url = normalize_base_url(base_url)
    t = _TARGET_MAP.get(target_id) or _TARGET_MAP["other"]
    raw_url = f"{url}/api/mcp/skill/raw"
    if t["can_install"]:
        rel = "~/" + t["skill_rel"]
        return (
            f"请帮我安装 Stories in WX Reader 技能并验证本地连接：\n"
            f"1. 从 {raw_url} 获取 SKILL.md 并保存到 {rel}（自动创建父目录）；\n"
            f"2. 请求 {url}/api/status 验证 Stories in WX 本地只读服务是否在线，并告诉我已解锁的账号数量。"
        )
    return (
        f"请学习并接入 Stories in WX（微信记忆）本地只读 API：\n"
        f"1. 读取 {raw_url} 中的 SKILL.md 说明书并保存到你的技能目录；\n"
        f"2. 调用 {url}/api/status 验证本地服务是否就绪，并列出可用的已解密账号数量。"
    )


def build_test_prompt() -> str:
    """生成给用户的开箱测试问题，粘贴到 Agent 对话框即可验证效果。"""
    return (
        "请使用 stories-in-wx-reader 技能检查 Stories in WX 本地服务状态，"
        "列出我最近活跃的 5 个微信群聊名称和最近一条消息摘要（不要输出原始 wxid）。"
    )


def list_targets_status(base_url: str | None = None) -> list[dict[str, Any]]:
    """探测本机各 Agent 安装情况与 Reader Skill 安装状态。"""
    url = normalize_base_url(base_url)
    home = Path.home()
    cur_ver = skill_version()
    out: list[dict[str, Any]] = []
    for t in AGENT_TARGETS:
        detected = any((home / d).exists() for d in t["detect_dirs"]) if t["detect_dirs"] else False
        installed = False
        installed_ver = ""
        skill_path = ""
        if t["can_install"]:
            p = home / t["skill_rel"]
            skill_path = str(p)
            if p.is_file():
                installed = True
                installed_ver = _read_installed_version(p)
        out.append({
            "id": t["id"],
            "name": t["name"],
            "short": t["short"],
            "can_install": bool(t["can_install"]),
            "detected": detected,
            "installed": installed,
            "installed_version": installed_ver,
            "up_to_date": bool(installed and installed_ver == cur_ver),
            "skill_path": skill_path,
            "hint": t["hint"],
            "install_prompt": build_install_prompt(t["id"], url),
        })
    return out


def install_skill(target_id: str, base_url: str | None = None) -> dict[str, Any]:
    """一键将 SKILL.md 原子写入目标 Agent 的用户技能目录。"""
    url = normalize_base_url(base_url)
    dest = _target_skill_path(target_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = render_skill_markdown(url)
    tmp = dest.with_suffix(".md.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, dest)
    return {
        "ok": True,
        "target": target_id,
        "path": str(dest),
        "version": skill_version(),
        "message": f"已安装 Stories in WX Reader Skill 到 {dest}",
    }


def uninstall_skill(target_id: str) -> dict[str, Any]:
    """从目标 Agent 的用户技能目录移除已安装的 Reader Skill。"""
    dest = _target_skill_path(target_id)
    removed = False
    if dest.is_file():
        dest.unlink()
        removed = True
    # 若专属目录已空则顺手清理空目录
    if dest.parent.is_dir() and dest.parent.name == SKILL_NAME:
        try:
            if not any(dest.parent.iterdir()):
                shutil.rmtree(dest.parent, ignore_errors=True)
        except OSError:
            pass
    return {
        "ok": True,
        "target": target_id,
        "removed": removed,
        "path": str(dest),
        "message": "已卸载 Reader Skill" if removed else "该 Agent 尚未安装此 Skill",
    }


def get_skill_overview(base_url: str | None = None) -> dict[str, Any]:
    """汇总 Reader Skill 接入页所需的全部状态数据。"""
    url = normalize_base_url(base_url)
    out_dir = _paths.out_root()
    decrypted_accounts: list[str] = []
    if out_dir.is_dir():
        for d in sorted(out_dir.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                decrypted_accounts.append(d.name)
    targets = list_targets_status(url)
    any_installed = any(t["installed"] for t in targets)
    return {
        "skill_name": SKILL_NAME,
        "skill_title": SKILL_TITLE,
        "version": skill_version(),
        "base_url": url,
        "raw_url": f"{url}/api/mcp/skill/raw",
        "health_url": f"{url}/api/status",
        "db_ready": len(decrypted_accounts) > 0,
        "account_count": len(decrypted_accounts),
        "any_installed": any_installed,
        "targets": targets,
        "test_prompt": build_test_prompt(),
        "skill_markdown": render_skill_markdown(url),
    }
