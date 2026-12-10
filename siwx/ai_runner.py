"""统一 AI 流式调度引擎（支持多协议 HTTP API + 本机 CLI Agent）。

零第三方网络依赖（纯 Python 标准库 urllib / subprocess）：
- HTTP API：OpenAI Chat Completions、OpenAI Responses、Anthropic Messages、Ollama
- 本机 CLI：Claude Code (claude)、Codex (codex)、Antigravity (agy)、OpenCode (opencode)

同时集中维护三类业务提示词：
1. 聊天关系深度分析（analyze）
2. 联系人结构化人物档案生成（profile）
3. 风格回复建议与角色模拟对话（draft_reply / roleplay）
"""
from __future__ import annotations

import json
import platform
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any, Iterator
from urllib.parse import urlsplit

from siwx.ai_providers import build_cli_env

_DEFAULT_TIMEOUT = 180


def _no_window_kwargs() -> dict[str, Any]:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _join_api_url(base_url: str, endpoint: str, default_prefix: str = "/v1") -> str:
    """智能拼接 API 端点地址，兼容用户填写裸域名、带 /v1 或已含完整路径。"""
    base = (base_url or "").strip().rstrip("/")
    ep = "/" + endpoint.lstrip("/")
    if base.endswith(ep):
        return base
    parts = urlsplit(base)
    path = (parts.path or "").rstrip("/")
    if not path:
        return f"{base}{default_prefix}{ep}"
    return f"{base}{ep}"


def _format_http_error(err: urllib.error.HTTPError) -> str:
    code = err.code
    body = ""
    try:
        raw = err.read().decode("utf-8", errors="replace").strip()
        try:
            j = json.loads(raw)
            if isinstance(j, dict):
                eobj = j.get("error")
                if isinstance(eobj, dict):
                    body = str(eobj.get("message") or eobj.get("type") or "")
                elif isinstance(eobj, str):
                    body = eobj
                elif j.get("message"):
                    body = str(j["message"])
        except Exception:
            body = raw[:240]
    except Exception:
        body = ""
    if code == 401:
        return f"认证失败 (HTTP 401)：请检查 API Key 是否有效或过期。{body}"
    if code == 403:
        return f"权限被拒 (HTTP 403)：当前密钥或渠道无权访问该模型。{body}"
    if code == 404:
        return f"接口地址或模型不存在 (HTTP 404)：请检查 Base URL / 协议 / 模型名。{body}"
    if code == 429:
        return f"请求频率或额度受限 (HTTP 429)：请稍后重试或切换其他渠道。{body}"
    return f"接口返回异常 (HTTP {code})：{body or err.reason}"


def _stream_openai_chat(
    engine: dict[str, Any],
    system_prompt: str,
    messages: list[dict[str, str]],
    max_tokens: int = 4096,
    temperature: float = 0.7,
) -> Iterator[str]:
    """流式调用 OpenAI Chat Completions 兼容接口。"""
    url = _join_api_url(engine["base_url"], "/chat/completions")
    model = engine.get("model") or "gpt-4o-mini"
    payload_msgs = []
    if system_prompt:
        payload_msgs.append({"role": "system", "content": system_prompt})
    payload_msgs.extend(messages)

    body = json.dumps({
        "model": model,
        "messages": payload_msgs,
        "stream": True,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }, ensure_ascii=False).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "User-Agent": "StoriesInWX/1.0",
    }
    if engine.get("api_key"):
        headers["Authorization"] = f"Bearer {engine['api_key']}"
    for k, v in (engine.get("headers") or {}).items():
        headers[k] = v

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT, context=ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype and "event-stream" not in ctype:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                choices = data.get("choices") or []
                if choices:
                    txt = ((choices[0].get("message") or {}).get("content") or "")
                    if txt:
                        yield str(txt)
                return

            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except Exception:
                        continue
                    choices = evt.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    text = delta.get("content")
                    if text:
                        yield str(text)
    except urllib.error.HTTPError as e:
        raise RuntimeError(_format_http_error(e)) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接到接口 {url}：{e.reason}") from e


def _stream_openai_responses(
    engine: dict[str, Any],
    system_prompt: str,
    messages: list[dict[str, str]],
    max_tokens: int = 4096,
) -> Iterator[str]:
    """流式调用 OpenAI Responses 接口（兼容 Codex 等新版端点）。"""
    url = _join_api_url(engine["base_url"], "/responses")
    model = engine.get("model") or "gpt-5"
    inp = [
        {"role": m["role"], "content": m["content"]}
        for m in messages
    ]
    payload: dict[str, Any] = {
        "model": model,
        "input": inp,
        "stream": True,
        "max_output_tokens": max_tokens,
    }
    if system_prompt:
        payload["instructions"] = system_prompt

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "User-Agent": "StoriesInWX/1.0",
    }
    if engine.get("api_key"):
        headers["Authorization"] = f"Bearer {engine['api_key']}"
    for k, v in (engine.get("headers") or {}).items():
        headers[k] = v

    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST",
    )
    ctx = ssl.create_default_context()
    emitted = False
    try:
        with urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT, context=ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype and "event-stream" not in ctype:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if data.get("output_text"):
                    yield str(data["output_text"])
                    return
                for item in data.get("output") or []:
                    for c in item.get("content") or []:
                        if c.get("text"):
                            yield str(c["text"])
                return

            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    evt = json.loads(data_str)
                except Exception:
                    continue
                etype = evt.get("type") or ""
                if etype == "response.output_text.delta" and evt.get("delta"):
                    emitted = True
                    yield str(evt["delta"])
                elif etype == "response.output_text.done" and not emitted and evt.get("text"):
                    emitted = True
                    yield str(evt["text"])
                elif etype == "error":
                    msg = (evt.get("error") or {}).get("message") or str(evt)
                    raise RuntimeError(f"模型返回错误：{msg}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(_format_http_error(e)) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接到接口 {url}：{e.reason}") from e


def _stream_anthropic(
    engine: dict[str, Any],
    system_prompt: str,
    messages: list[dict[str, str]],
    max_tokens: int = 4096,
    temperature: float = 0.7,
) -> Iterator[str]:
    """流式调用 Anthropic Messages 接口（兼容 Claude 官方及各类中转）。"""
    url = _join_api_url(engine["base_url"], "/messages")
    model = engine.get("model") or "claude-sonnet-4-5"
    clean_msgs = [
        {"role": "user" if m["role"] != "assistant" else "assistant", "content": m["content"]}
        for m in messages
    ]
    payload: dict[str, Any] = {
        "model": model,
        "messages": clean_msgs,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
    }
    if system_prompt:
        payload["system"] = system_prompt

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "anthropic-version": "2023-06-01",
        "User-Agent": "StoriesInWX/1.0",
    }
    if engine.get("api_key"):
        headers["x-api-key"] = engine["api_key"]
        headers["Authorization"] = f"Bearer {engine['api_key']}"
    for k, v in (engine.get("headers") or {}).items():
        headers[k] = v

    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT, context=ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype and "event-stream" not in ctype:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for blk in data.get("content") or []:
                    if blk.get("type") == "text" and blk.get("text"):
                        yield str(blk["text"])
                return

            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    evt = json.loads(data_str)
                except Exception:
                    continue
                etype = evt.get("type") or ""
                if etype == "content_block_delta":
                    delta = evt.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield str(delta["text"])
                elif etype == "error":
                    msg = (evt.get("error") or {}).get("message") or str(evt)
                    raise RuntimeError(f"Anthropic 返回错误：{msg}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(_format_http_error(e)) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接到接口 {url}：{e.reason}") from e


def _stream_ollama(
    engine: dict[str, Any],
    system_prompt: str,
    messages: list[dict[str, str]],
) -> Iterator[str]:
    """流式调用本机 Ollama HTTP 接口。"""
    model = engine.get("model") or ""
    if not model:
        raise RuntimeError("请先为 Ollama 选择一个本机已拉取的模型")
    url = "http://127.0.0.1:11434/api/chat"
    payload_msgs = []
    if system_prompt:
        payload_msgs.append({"role": "system", "content": system_prompt})
    payload_msgs.extend(messages)
    req = urllib.request.Request(
        url,
        data=json.dumps({"model": model, "messages": payload_msgs, "stream": True}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except Exception:
                    continue
                msg = evt.get("message") or {}
                if msg.get("content"):
                    yield str(msg["content"])
                if evt.get("done"):
                    break
    except urllib.error.URLError as e:
        raise RuntimeError(f"连接本机 Ollama (127.0.0.1:11434) 失败，请确认 Ollama 已启动：{e.reason}") from e


def _compose_cli_prompt(system_prompt: str, messages: list[dict[str, str]]) -> str:
    """把系统指令和多轮对话拼装为适合本机 CLI stdin 一次性读取的纯文本。"""
    parts: list[str] = []
    if system_prompt:
        parts.append(f"<system_instructions>\n{system_prompt}\n</system_instructions>")
    if len(messages) == 1:
        parts.append(messages[0]["content"])
    else:
        conv = []
        for m in messages[:-1]:
            role = "用户" if m["role"] == "user" else "助手"
            conv.append(f"【{role}】\n{m['content']}")
        if conv:
            parts.append("<conversation_history>\n" + "\n\n".join(conv) + "\n</conversation_history>")
        parts.append("<current_request>\n" + messages[-1]["content"] + "\n</current_request>")
    return "\n\n".join(parts)


def _extract_cli_json_chunk(cli_type: str, obj: dict[str, Any], state: dict[str, Any]) -> str:
    """从各家 CLI 的 stream-json / jsonl 事件中提取增量文本。"""
    etype = str(obj.get("type") or "")

    # Claude Code stream-json
    if cli_type == "claude":
        if etype == "stream_event":
            ev = obj.get("event") or {}
            if ev.get("type") == "content_block_delta":
                delta = ev.get("delta") or {}
                txt = delta.get("text") or ""
                if txt:
                    state["streamed"] = True
                    return str(txt)
        elif etype == "assistant" and not state.get("streamed"):
            msg = obj.get("message") or {}
            texts = [
                str(b.get("text") or "")
                for b in (msg.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            full = "".join(texts)
            if full:
                state["streamed"] = True
                return full
        elif etype == "result" and not state.get("streamed"):
            res = obj.get("result")
            if isinstance(res, str) and res:
                state["streamed"] = True
                return res
        return ""

    # Codex exec --json
    if cli_type == "codex":
        if etype in ("item.completed", "item.updated"):
            item = obj.get("item") or {}
            if item.get("type") in ("agent_message", "message"):
                txt = str(item.get("text") or "")
                if not txt and isinstance(item.get("content"), list):
                    txt = "".join(
                        str(c.get("text") or "")
                        for c in item["content"]
                        if isinstance(c, dict)
                    )
                prev = str(state.get("codex_last") or "")
                if txt and len(txt) > len(prev) and txt.startswith(prev):
                    diff = txt[len(prev):]
                    state["codex_last"] = txt
                    state["streamed"] = True
                    return diff
                if txt and etype == "item.completed" and not state.get("streamed"):
                    state["codex_last"] = txt
                    state["streamed"] = True
                    return txt
        elif etype == "response.output_text.delta" and obj.get("delta"):
            state["streamed"] = True
            return str(obj["delta"])
        return ""

    # Antigravity (agy) & OpenCode 通用 JSON 事件兼容
    if obj.get("delta"):
        d = obj["delta"]
        if isinstance(d, str):
            state["streamed"] = True
            return d
        if isinstance(d, dict) and d.get("text"):
            state["streamed"] = True
            return str(d["text"])
    if etype == "text" and isinstance(obj.get("part"), dict) and obj["part"].get("text"):
        state["streamed"] = True
        return str(obj["part"]["text"])
    if etype in ("assistant", "message") and isinstance(obj.get("message"), dict):
        content = obj["message"].get("content")
        if isinstance(content, str) and content and not state.get("streamed"):
            state["streamed"] = True
            return content
        if isinstance(content, list) and not state.get("streamed"):
            txt = "".join(
                str(b.get("text") or "")
                for b in content
                if isinstance(b, dict) and b.get("type") in ("text", "output_text")
            )
            if txt:
                state["streamed"] = True
                return txt
    if etype == "result" and isinstance(obj.get("result"), str) and not state.get("streamed"):
        state["streamed"] = True
        return obj["result"]
    if isinstance(obj.get("text"), str) and etype not in ("thinking", "reasoning", "tool_use", "tool_result"):
        state["streamed"] = True
        return obj["text"]
    return ""


def _stream_local_cli(
    engine: dict[str, Any],
    system_prompt: str,
    messages: list[dict[str, str]],
) -> Iterator[str]:
    """流式调用本机已安装的 Agent CLI（通过 stdin 传入上下文，关闭连接时自动回收子进程）。"""
    cli_type = engine["cli_type"]
    if cli_type == "ollama":
        yield from _stream_ollama(engine, system_prompt, messages)
        return

    exe = engine.get("path") or ""
    if not exe:
        raise RuntimeError(f"未找到本机 CLI 可执行文件：{cli_type}")
    model = (engine.get("model") or "").strip()
    prompt_text = _compose_cli_prompt(system_prompt, messages)

    if cli_type == "claude":
        cmd = [
            exe, "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--no-session-persistence",
            "--tools", "",
        ]
        if model:
            cmd.extend(["--model", model])
    elif cli_type == "codex":
        cmd = [
            exe, "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "-s", "read-only",
            "--json",
            "-",
        ]
        if model:
            cmd.extend(["-m", model])
    elif cli_type == "agy":
        cmd = [
            exe, "-p",
            "--output-format", "stream-json",
            "--disable-slash-commands",
        ]
        if model:
            cmd.extend(["--model", model])
    elif cli_type == "opencode":
        cmd = [exe, "run", "--archived", "--format", "json"]
        if model:
            cmd.extend(["-m", model])
    else:
        raise RuntimeError(f"暂不支持的本地 CLI 类型：{cli_type}")

    env = build_cli_env()
    # 避免在当前会话嵌套某些 CLI 环境变量检测导致拒绝启动
    env.pop("CLAUDECODE", None)
    # 强制子进程默认使用 UTF-8 编码输出，避免 Windows cp1252/cp936 管道写出中文崩溃
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        bufsize=1,
        **_no_window_kwargs(),
    )

    # 独立守护线程持续排空 stderr，防止子进程输出较多诊断信息写满管道缓冲区导致死锁
    stderr_lines: deque[str] = deque(maxlen=64)

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            for err_ln in proc.stderr:
                stderr_lines.append(err_ln)
        except Exception:
            pass

    stderr_thread = threading.Thread(
        target=_drain_stderr, name="siwx-ai-cli-stderr", daemon=True
    )
    stderr_thread.start()

    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(prompt_text)
        proc.stdin.close()

        state: dict[str, Any] = {"streamed": False}
        plain_lines: list[str] = []

        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            stripped = line.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    obj = json.loads(stripped)
                    if isinstance(obj, dict):
                        chunk = _extract_cli_json_chunk(cli_type, obj, state)
                        if chunk:
                            yield chunk
                        continue
                except Exception:
                    pass
            # 非 JSON 文本行直接透传（兜底兼容纯文本 CLI 输出）
            plain_lines.append(line)
            if not state.get("streamed"):
                yield line + "\n"

        rc = proc.wait(timeout=15)
        stderr_thread.join(timeout=2.0)
        if rc != 0 and not state.get("streamed") and not plain_lines:
            stderr_txt = "".join(stderr_lines).strip()
            raise RuntimeError(f"{engine['name']} 执行失败 (退出码 {rc})：{stderr_txt[:360] or '请检查该 CLI 是否已登录'}")
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        stderr_thread.join(timeout=1.0)


def stream_completion(
    engine: dict[str, Any],
    system_prompt: str,
    messages: list[dict[str, str]],
    max_tokens: int = 4096,
    temperature: float = 0.7,
) -> Iterator[str]:
    """统一流式入口：根据引擎类型路由至本机 CLI 或对应 HTTP 协议。"""
    if engine["kind"] == "cli":
        yield from _stream_local_cli(engine, system_prompt, messages)
        return

    protocol = engine.get("protocol") or "openai-chat"
    if protocol == "anthropic":
        yield from _stream_anthropic(engine, system_prompt, messages, max_tokens=max_tokens, temperature=temperature)
    elif protocol == "openai-responses":
        yield from _stream_openai_responses(engine, system_prompt, messages, max_tokens=max_tokens)
    else:
        yield from _stream_openai_chat(engine, system_prompt, messages, max_tokens=max_tokens, temperature=temperature)


def test_engine(engine: dict[str, Any]) -> dict[str, Any]:
    """轻量测试引擎可用性与延迟。"""
    t0 = time.perf_counter()
    if engine["kind"] == "cli":
        if engine["cli_type"] == "ollama":
            req = urllib.request.Request("http://127.0.0.1:11434/api/tags", method="GET")
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                n = len(data.get("models") or [])
                return {
                    "ok": True,
                    "ms": round((time.perf_counter() - t0) * 1000),
                    "detail": f"Ollama 本地服务连接正常，已发现 {n} 个模型",
                }
            except Exception as e:
                return {"ok": False, "ms": 0, "detail": f"Ollama 服务未运行：{e}"}
        exe = engine.get("path") or ""
        if not exe:
            return {"ok": False, "ms": 0, "detail": "未找到命令行可执行文件"}
        return {
            "ok": True,
            "ms": round((time.perf_counter() - t0) * 1000),
            "detail": f"已就绪：{exe}",
        }

    # API 引擎发一次极短对话验证连通性与鉴权
    try:
        chunks = list(stream_completion(
            engine,
            system_prompt="你是连接测试助手，只需简短回复 OK。",
            messages=[{"role": "user", "content": "请回复 OK"}],
            max_tokens=16,
            temperature=0.0,
        ))
        reply = "".join(chunks).strip()[:40]
        return {
            "ok": True,
            "ms": round((time.perf_counter() - t0) * 1000),
            "detail": f"连接成功，模型响应：{reply or 'OK'}",
        }
    except Exception as e:
        return {
            "ok": False,
            "ms": round((time.perf_counter() - t0) * 1000),
            "detail": str(e),
        }


# ── 三大核心场景提示词构造 ─────────────────────────────────────────

def build_analysis_prompts(
    ctx: dict[str, Any],
    profile: dict[str, Any] | None,
    question: str,
    history: list[dict[str, str]] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """构造「指定联系人聊天深度分析」的系统提示与多轮消息。"""
    display = ctx["meta"]["display"]
    kind_label = "微信群聊" if ctx["meta"]["is_group"] else "微信好友"

    profile_note = ""
    if profile and profile.get("summary"):
        profile_note = (
            f"\n\n## 已有的人物档案参考\n"
            f"- 关系定位：{profile.get('relation', '')}\n"
            f"- 总览：{profile.get('summary', '')}\n"
            f"- 沟通风格：{profile.get('speaking_style', '')}\n"
        )

    system_prompt = (
        f"你是用户的私人「微信记忆 AI 分析师」。现在用户正在分析与{kind_label}「{display}」的聊天数据。\n"
        "请严格遵守以下原则：\n"
        "1. 所有判断、洞察与时间节点必须基于下方提供的真实统计数据、聊天样本和朋友圈内容，绝不凭空编造未出现过的事件；\n"
        "2. 表达清晰自然、有洞察力且带有人情味，适当引用具体对话片段或日期作为佐证；\n"
        "3. 使用结构优雅的中文 Markdown 排版（小标题、要点列表、加粗重点、必要时用引用块），避免空洞套话。\n\n"
        f"{ctx['prompt_bundle']}{profile_note}"
    )

    msgs: list[dict[str, str]] = []
    for h in (history or [])[-8:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        content = str(h.get("content") or "").strip()
        if content:
            msgs.append({"role": role, "content": content[:2500]})
    msgs.append({"role": "user", "content": question.strip()})
    return system_prompt, msgs


def build_profile_prompts(ctx: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
    """构造「一键生成联系人人物档案与对话风格 Skill」的提示词。"""
    display = ctx["meta"]["display"]
    is_group = ctx["meta"]["is_group"]

    system_prompt = (
        "你是资深人际洞察与对话风格提炼专家。请根据下面给出的微信真实统计数据、聊天记录样本与朋友圈动态，"
        f"为「{display}」（{'群聊' if is_group else '联系人'}）提炼一份结构精细、真实有据的人物档案与对话风格 Skill。\n\n"
        "请严格返回一个标准 JSON 对象（可用 ```json ... ``` 包裹，不要添加多余闲聊），无明确依据的维度请留空字符串或空数组，绝不编造：\n"
        "{\n"
        '  "relation": "一句话关系定位（如：大学铁哥们 / 亲密恋人 / 靠谱同事 / 核心项目群）",\n'
        '  "summary": "120字以内的人物/关系总览，真实具体，有温度",\n'
        '  "nicknames": "双方平时的互称与称呼特点",\n'
        '  "identity_home": "身份、职业/学校、所在城市或住处线索（无依据留空）",\n'
        '  "family_friends": "提到的家人、亲友或共同熟人关系（无依据留空）",\n'
        '  "speaking_style": "对方的语言风格、句长节奏、标点/表情习惯、情绪表达特点",\n'
        '  "my_style_with_them": "我平时和对方聊天时的语气、松弛度与回复特点",\n'
        '  "how_we_get_along": "我们怎么相处：双方的亲疏分寸、主动节奏、默契点与边界感",\n'
        '  "catchphrases": ["对方高频口头禅或常用表达，最多8个"],\n'
        '  "interests": ["对方兴趣爱好、喜欢的事物或常聊话题，最多8个"],\n'
        '  "dislikes_taboos": ["对方明确讨厌的事物、烦感的话题或沟通雷区，最多6个"],\n'
        '  "plans_concerns": [{"text": "TA 近期在意的事、心愿、约定或打算", "quote": "原话摘录（10-40字，严格出自聊天原文）", "month": "YYYY-MM"}],\n'
        '  "health_recent": "身体近况、作息或近期生活状态（无依据留空）",\n'
        '  "private_notes": [{"category": "健康/财务/感情/私密", "text": "涉及隐私或敏感的记忆条目", "quote": "原话摘录", "month": "YYYY-MM", "status": "pending"}],\n'
        '  "active_hours": "互动时间规律与作息特点",\n'
        '  "key_memories": ["从记录中提炼的3-6个重要共同事件、约定或有趣回忆（尽量带大致时间）"],\n'
        '  "communication_tips": "和 TA 沟通时最有效的方式、偏好与实用建议",\n'
        '  "skill_prompt": "一段150-280字可直接给 AI 使用的风格指令：明确说明如何模拟自然口语、保持何种关系分寸、避开哪些雷区、绝不出现 AI 腔"\n'
        "}\n\n"
        f"{ctx['prompt_bundle']}"
    )
    user_msg = f"请立即为「{display}」生成上述完整 JSON 格式的人物档案与对话风格 Skill。"
    return system_prompt, [{"role": "user", "content": user_msg}]


def build_style_prompts(
    ctx: dict[str, Any],
    profile: dict[str, Any] | None,
    style_mode: str,
    tone: str,
    user_input: str,
    history: list[dict[str, str]] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """构造「帮我拟回复（贴合我的风格）」或「按 TA 风格模拟对话」提示词。"""
    display = ctx["meta"]["display"]
    skill_rule = (profile or {}).get("skill_prompt") or ""
    pairs = (profile or {}).get("few_shot_pairs") or ctx.get("few_shot_pairs") or []

    few_shot_lines = []
    for p in pairs[:10]:
        if p.get("direction") == "me_to_other":
            few_shot_lines.append(f"我：{p.get('me', '')}\n{display}：{p.get('other', '')}")
        else:
            few_shot_lines.append(f"{display}：{p.get('other', '')}\n我：{p.get('me', '')}")
    few_shot_block = "\n---\n".join(few_shot_lines) if few_shot_lines else "（参考下方近期聊天记录）"

    profile_block = ""
    if profile and profile.get("allow_ai_ref", True):
        lines = [
            f"## 「{display}」人物档案与 Skill 规范",
            f"- 关系：{profile.get('relation', '好友')}",
        ]
        if profile.get("nicknames"):
            lines.append(f"- 称呼：{profile['nicknames']}")
        if profile.get("identity_home"):
            lines.append(f"- 身份与住处：{profile['identity_home']}")
        if profile.get("speaking_style"):
            lines.append(f"- TA 的说话风格：{profile['speaking_style']}")
        if profile.get("my_style_with_them"):
            lines.append(f"- 我的平时语气：{profile['my_style_with_them']}")
        if profile.get("how_we_get_along"):
            lines.append(f"- 我们怎么相处：{profile['how_we_get_along']}")
        if profile.get("catchphrases"):
            lines.append(f"- 口头禅：{'、'.join(profile['catchphrases'])}")
        if profile.get("dislikes_taboos"):
            lines.append(f"- 讨厌与雷区（务必避开）：{'、'.join(profile['dislikes_taboos'])}")
        plans = [p.get("text") for p in (profile.get("plans_concerns") or []) if isinstance(p, dict) and p.get("text")]
        if plans:
            lines.append(f"- TA 近期在意与打算：{'；'.join(plans[:5])}")
        if profile.get("communication_tips"):
            lines.append(f"- 沟通注意：{profile['communication_tips']}")
        profile_block = "\n".join(lines) + "\n"
    if skill_rule and (not profile or profile.get("allow_ai_ref", True)):
        profile_block += f"\n### 风格执行指令\n{skill_rule}\n"

    tone_map = {
        "natural": "完全贴合我平时和 TA 聊天的自然日常语气",
        "warm": "真诚走心、带一点关心与温度",
        "funny": "轻松幽默、带点熟人调侃和松弛感",
        "polite": "礼貌得体、清晰克制、分寸感好",
        "brief": "简短利落、像随手秒回的一句话",
    }
    tone_desc = tone_map.get(tone or "natural", tone_map["natural"])

    if style_mode == "roleplay":
        system_prompt = (
            f"现在请你**完全进入角色**，扮演微信联系人「{display}」，与用户（也就是“我”）进行微信模拟对话。\n"
            "严格遵守：\n"
            "1. 模仿「{display}」真实的句长、标点习惯、口头禅、表情频率和性格态度；\n"
            "2. 直接输出 TA 会发在微信里的那句话（可以像真发微信一样简短，必要时分 1~2 行），绝对不要加括号旁白、不要暴露你是 AI；\n"
            "3. 结合你们的真实历史记忆和关系亲疏自然接话。\n\n"
            f"{profile_block}\n"
            f"## 真实聊天范例\n{few_shot_block}\n\n"
            f"## 近期真实语境参考\n{ctx['sample_text'][-6000:]}"
        ).replace("{display}", display)
        msgs: list[dict[str, str]] = []
        for h in (history or [])[-12:]:
            role = "assistant" if h.get("role") == "assistant" else "user"
            c = str(h.get("content") or "").strip()
            if c:
                msgs.append({"role": role, "content": c[:1500]})
        msgs.append({"role": "user", "content": user_input.strip()})
        return system_prompt, msgs

    # 默认：draft_reply（帮我按自己的风格草拟回复）
    system_prompt = (
        f"你是用户的微信高情商「替身回复顾问」。用户正在思考怎么回复「{display}」发来的消息。\n"
        f"本次期望语气：**{tone_desc}**。\n"
        "请严格按照以下要求输出：\n"
        "1. 深度模仿“我”平时和 TA 聊天时的真实字数、语气、标点和熟络程度，**彻底去除 AI 味、客套腔和书面语**；\n"
        "2. 给出 **3 条可直接复制发送的回复候选**，每条用简短标签区分风格（如「方案 1 · 最自然」「方案 2 · 轻松接梗」「方案 3 · 推进话题」），每条正文单独一行方便复制；\n"
        "3. 最后用 1 句话点出这样回为什么合适，不要长篇大论。\n\n"
        f"{profile_block}\n"
        f"## 我和「{display}」的真实聊天范例\n{few_shot_block}\n\n"
        f"## 近期对话语境\n{ctx['sample_text'][-6000:]}"
    )
    msgs = []
    for h in (history or [])[-6:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        c = str(h.get("content") or "").strip()
        if c:
            msgs.append({"role": role, "content": c[:1500]})
    msgs.append({
        "role": "user",
        "content": f"「{display}」刚给我发了：\n{user_input.strip()}\n\n请按我的风格给我拟 3 条回复。",
    })
    return system_prompt, msgs
