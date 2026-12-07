"""联系人人物档案（Profile）与对话风格 Skill 持久化管理。

每个联系人的档案按账号隔离保存在用户数据目录：
`data_dir()/ai_profiles/<safe_account>/<md5(username)>.json`

职责：
1. 增删改查联系人人物档案；
2. 宽容解析 AI 返回的 JSON/Markdown 建档结果（不因格式小偏差报错）；
3. 将人物档案 + 真实对话样本按需渲染为标准 `SKILL.md` 文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from siwx import logger as log
from siwx import paths, validate


def _profiles_root(account: str) -> Path:
    if not validate.valid_account(account):
        raise ValueError(f"无效账号名: {account}")
    return paths.data_dir() / "ai_profiles" / account


def _profile_file(account: str, username: str) -> Path:
    if not username:
        raise ValueError("联系人标识不能为空")
    digest = hashlib.md5(username.encode("utf-8")).hexdigest()
    return _profiles_root(account) / f"{digest}.json"


def _norm_str_list(val: Any, limit: int = 16) -> list[str]:
    if isinstance(val, list):
        out = [str(x).strip() for x in val if str(x).strip()]
    elif isinstance(val, str):
        out = [x.strip(" -•·") for x in re.split(r"[\n,，、;；]+", val) if x.strip(" -•·")]
    else:
        out = []
    # 去重保序
    seen: set[str] = set()
    uniq: list[str] = []
    for item in out:
        if item not in seen:
            seen.add(item)
            uniq.append(item)
    return uniq[:limit]


def _norm_quote_items(val: Any, limit: int = 10) -> list[dict[str, str]]:
    """规整带原话与月份的条目（如「在意与打算」）。"""
    out: list[dict[str, str]] = []
    if isinstance(val, list):
        for item in val:
            if isinstance(item, dict):
                text = str(item.get("text") or item.get("summary") or "").strip()
                quote = str(item.get("quote") or "").strip()[:160]
                month = str(item.get("month") or item.get("time") or "").strip()[:24]
                if text:
                    out.append({"text": text[:240], "quote": quote, "month": month})
            elif isinstance(item, str) and item.strip():
                out.append({"text": item.strip()[:240], "quote": "", "month": ""})
    elif isinstance(val, str) and val.strip():
        for ln in val.splitlines():
            s = ln.strip(" -•·")
            if s:
                out.append({"text": s[:240], "quote": "", "month": ""})
    return out[:limit]


def _norm_private_notes(val: Any, limit: int = 16) -> list[dict[str, str]]:
    """规整隐私分权记忆条目（pending=待确认 / private=只给我看 / shared=允许AI引用）。"""
    out: list[dict[str, str]] = []
    if not isinstance(val, list):
        return out
    for idx, item in enumerate(val):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        status = str(item.get("status") or "pending").strip().lower()
        if status not in ("pending", "private", "shared"):
            status = "pending"
        out.append({
            "id": str(item.get("id") or f"pn_{idx + 1}"),
            "category": str(item.get("category") or "私密备注").strip()[:24],
            "text": text[:260],
            "quote": str(item.get("quote") or "").strip()[:160],
            "month": str(item.get("month") or "").strip()[:24],
            "status": status,
        })
    return out[:limit]


def _normalize_profile(data: dict[str, Any], account: str, username: str) -> dict[str, Any]:
    """将任意输入规整为统一的人物档案结构（向后兼容旧版档案并支持精细记忆维度与隐私分权）。"""
    return {
        "account": account,
        "username": username,
        "display": str(data.get("display") or username).strip(),
        "is_group": bool(data.get("is_group", username.endswith("@chatroom"))),
        "updated_at": int(data.get("updated_at") or time.time()),
        "msg_count": int(data.get("msg_count") or 0),
        "sns_count": int(data.get("sns_count") or 0),
        "allow_ai_ref": bool(data.get("allow_ai_ref", True)),
        "relation": str(data.get("relation") or "").strip(),
        "summary": str(data.get("summary") or "").strip(),
        "nicknames": str(data.get("nicknames") or "").strip(),
        "identity_home": str(data.get("identity_home") or "").strip(),
        "family_friends": str(data.get("family_friends") or "").strip(),
        "speaking_style": str(data.get("speaking_style") or "").strip(),
        "my_style_with_them": str(data.get("my_style_with_them") or "").strip(),
        "how_we_get_along": str(data.get("how_we_get_along") or "").strip(),
        "catchphrases": _norm_str_list(data.get("catchphrases"), 14),
        "interests": _norm_str_list(data.get("interests"), 14),
        "dislikes_taboos": _norm_str_list(data.get("dislikes_taboos"), 12),
        "plans_concerns": _norm_quote_items(data.get("plans_concerns"), 10),
        "health_recent": str(data.get("health_recent") or "").strip(),
        "private_notes": _norm_private_notes(data.get("private_notes"), 16),
        "active_hours": str(data.get("active_hours") or "").strip(),
        "key_memories": _norm_str_list(data.get("key_memories"), 12),
        "communication_tips": str(data.get("communication_tips") or "").strip(),
        "skill_prompt": str(data.get("skill_prompt") or "").strip(),
        "few_shot_pairs": [
            {
                "other": str(p.get("other") or "")[:150],
                "me": str(p.get("me") or "")[:150],
                "direction": str(p.get("direction") or "other_to_me"),
            }
            for p in (data.get("few_shot_pairs") or [])[:12]
            if isinstance(p, dict) and (p.get("other") or p.get("me"))
        ],
        "raw_markdown": str(data.get("raw_markdown") or "").strip(),
    }


def filter_profile_for_ai(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    """按隐私分权过滤人物档案：仅保留允许 AI 引用的字段，严禁泄露「待确认 / 只给我看」内容。"""
    if not profile:
        return None
    if not profile.get("allow_ai_ref", True):
        return None
    safe = dict(profile)
    # 仅保留用户显式授权 shared 的敏感记忆
    shared_notes = [
        n for n in (profile.get("private_notes") or [])
        if isinstance(n, dict) and n.get("status") == "shared"
    ]
    safe["private_notes"] = shared_notes
    return safe


def list_profiles(account: str) -> list[dict[str, Any]]:
    """列出指定账号下所有已保存的人物档案摘要。"""
    root = _profiles_root(account)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for fp in root.glob("*.json"):
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("username"):
                out.append({
                    "username": d["username"],
                    "display": d.get("display") or d["username"],
                    "relation": d.get("relation") or "",
                    "summary": (d.get("summary") or "")[:120],
                    "updated_at": int(d.get("updated_at") or 0),
                    "msg_count": int(d.get("msg_count") or 0),
                    "has_skill": bool(d.get("skill_prompt")),
                })
        except Exception as e:
            log.warn("ai", f"读取人物档案失败 {fp.name}: {e}")
    out.sort(key=lambda x: x["updated_at"], reverse=True)
    return out


def get_profile(account: str, username: str) -> dict[str, Any] | None:
    """获取单个联系人的完整档案，不存在返回 None。"""
    fp = _profile_file(account, username)
    if not fp.is_file():
        return None
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return _normalize_profile(raw, account, username)
    except Exception as e:
        log.warn("ai", f"解析人物档案失败 {fp.name}: {e}")
        return None


def save_profile(account: str, username: str, data: dict[str, Any]) -> dict[str, Any]:
    """保存或更新单个联系人的人物档案（原子落盘）。"""
    existing = get_profile(account, username) or {}
    merged = dict(existing)
    merged.update(data)
    merged["updated_at"] = int(time.time())
    profile = _normalize_profile(merged, account, username)

    fp = _profile_file(account, username)
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.with_suffix(".tmp")
    tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if os.name != "nt":
            os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, fp)
    return profile


def delete_profile(account: str, username: str) -> bool:
    """删除联系人档案。"""
    fp = _profile_file(account, username)
    if not fp.is_file():
        return False
    fp.unlink(missing_ok=True)
    return True


def _extract_json_block(text: str) -> dict[str, Any] | None:
    """宽容提取模型输出中的 JSON 对象（支持 ```json 代码块或裸花括号）。"""
    s = (text or "").strip()
    if not s:
        return None
    # 1. 优先匹配 ```json ... ```
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", s, re.I)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    # 2. 尝试提取首尾大括号之间的内容
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def parse_profile_from_ai(
    raw_text: str,
    account: str,
    username: str,
    display: str,
    stats: dict[str, Any],
    sns_count: int = 0,
    few_shot_pairs: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """将 AI 生成的建档输出解析为标准化档案结构，解析失败时自动降级兜底。"""
    parsed = _extract_json_block(raw_text) or {}
    if not parsed:
        # 模型未按 JSON 返回时，直接将正文作为总结兜底，不丢内容
        parsed = {
            "relation": "微信联系人",
            "summary": raw_text.strip()[:600],
            "raw_markdown": raw_text.strip(),
        }
    else:
        parsed["raw_markdown"] = raw_text.strip()

    parsed.setdefault("display", display)
    parsed["msg_count"] = int(stats.get("total") or 0)
    parsed["sns_count"] = int(sns_count or 0)
    if not parsed.get("active_hours") and stats.get("peak_hours"):
        parsed["active_hours"] = f"最常在 {stats['peak_hours']} 活跃"
    if few_shot_pairs is not None:
        parsed["few_shot_pairs"] = few_shot_pairs

    # 若模型没生成 skill_prompt，自动依据结构化字段组装一份高质量默认规则
    if not str(parsed.get("skill_prompt") or "").strip():
        parsed["skill_prompt"] = _build_default_skill_prompt(display, parsed)

    return _normalize_profile(parsed, account, username)


def _build_default_skill_prompt(display: str, p: dict[str, Any]) -> str:
    lines = [
        f"你正在协助处理与微信联系人「{display}」的对话。",
    ]
    if p.get("relation"):
        lines.append(f"- 双方关系：{p['relation']}")
    if p.get("nicknames"):
        lines.append(f"- 称呼习惯：{p['nicknames']}")
    if p.get("speaking_style"):
        lines.append(f"- 对方说话风格：{p['speaking_style']}")
    if p.get("my_style_with_them"):
        lines.append(f"- 我平时与 TA 的沟通风格：{p['my_style_with_them']}")
    phrases = _norm_str_list(p.get("catchphrases"), 8)
    if phrases:
        lines.append(f"- 常见口头禅/高频词：{'、'.join(phrases)}")
    if p.get("communication_tips"):
        lines.append(f"- 沟通要点：{p['communication_tips']}")
    lines.append("- 回复必须自然口语化，贴合微信日常聊天节奏，绝不使用公文腔、列表体或机械客套。")
    return "\n".join(lines)


def render_skill_markdown(profile: dict[str, Any]) -> str:
    """将已保存的人物档案按需导出为标准 SKILL.md 文档。"""
    display = profile.get("display") or profile.get("username") or "contact"
    slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+", "-", display).strip("-") or "wechat-contact"
    skill_name = f"wechat-style-{slug[:32]}"
    relation = profile.get("relation") or "微信好友"

    lines = [
        "---",
        f"name: {skill_name}",
        f'description: "基于微信真实聊天记录提炼的「{display}」（{relation}）人物档案与对话风格规范。用于分析关系、草拟高情商自然回复或模拟对话。"',
        "---",
        "",
        f"# 「{display}」人物档案与对话风格 Skill",
        "",
        "## 1. 关系与人物画像",
        f"- **联系人**：{display}（`{profile.get('username', '')}`）",
        f"- **关系定位**：{relation}",
    ]
    if profile.get("nicknames"):
        lines.append(f"- **称呼习惯**：{profile['nicknames']}")
    if profile.get("identity_home"):
        lines.append(f"- **身份与住处**：{profile['identity_home']}")
    if profile.get("family_friends"):
        lines.append(f"- **家人与亲友**：{profile['family_friends']}")
    if profile.get("active_hours"):
        lines.append(f"- **活跃时段**：{profile['active_hours']}")
    if profile.get("summary"):
        lines.extend(["", "### 人物总览", profile["summary"]])

    lines.extend(["", "## 2. 沟通与相处方式"])
    if profile.get("speaking_style"):
        lines.append(f"- **TA 的说话风格**：{profile['speaking_style']}")
    if profile.get("my_style_with_them"):
        lines.append(f"- **我与 TA 聊天时的风格**：{profile['my_style_with_them']}")
    if profile.get("how_we_get_along"):
        lines.append(f"- **我们怎么相处**：{profile['how_we_get_along']}")
    if profile.get("catchphrases"):
        lines.append(f"- **高频词 / 口头禅**：{'、'.join(profile['catchphrases'])}")
    if profile.get("interests"):
        lines.append(f"- **兴趣与喜欢**：{'、'.join(profile['interests'])}")
    if profile.get("dislikes_taboos"):
        lines.append(f"- **讨厌与雷区**：{'、'.join(profile['dislikes_taboos'])}")
    if profile.get("communication_tips"):
        lines.append(f"- **相处与沟通建议**：{profile['communication_tips']}")

    plans = profile.get("plans_concerns") or []
    if plans:
        lines.extend(["", "## 3. 近期在意与打算"])
        for it in plans:
            if isinstance(it, dict) and it.get("text"):
                m_s = f"[{it['month']}] " if it.get("month") else ""
                q_s = f"（原话：“{it['quote']}”）" if it.get("quote") else ""
                lines.append(f"- {m_s}{it['text']}{q_s}")

    if profile.get("key_memories"):
        lines.extend(["", "## 4. 重要记忆与事件"])
        for mem in profile["key_memories"]:
            lines.append(f"- {mem}")

    lines.extend([
        "",
        "## 4. 回复与风格执行规则（System Prompt）",
        "",
        profile.get("skill_prompt") or _build_default_skill_prompt(display, profile),
    ])

    pairs = profile.get("few_shot_pairs") or []
    if pairs:
        lines.extend(["", "## 5. 真实聊天语境范例（Few-Shot）", ""])
        for idx, pair in enumerate(pairs[:10], 1):
            if pair.get("direction") == "me_to_other":
                lines.append(f"{idx}. **我**：{pair.get('me', '')}  \n   **{display}**：{pair.get('other', '')}")
            else:
                lines.append(f"{idx}. **{display}**：{pair.get('other', '')}  \n   **我**：{pair.get('me', '')}")

    lines.append("")
    return "\n".join(lines)
