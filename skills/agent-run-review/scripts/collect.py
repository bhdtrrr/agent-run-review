"""Project OpenHands events onto a small allowlist before storing them."""
import json
import os
import re
import shlex
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ledger import utc


def identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[\w.:/@+-]{1,240}", value) else ""


def outcome(result, tool):
    if not isinstance(result, dict):
        return "unknown"
    meta = result.get("metadata") or {}
    code = result.get("exit_code", result.get("returncode"))
    if code is None and isinstance(meta, dict):
        code = meta.get("exit_code")
    if result.get("is_error") is True or result.get("isError") is True:
        return "failed"
    if type(code) is int:
        if code == -1:
            return "unknown"
        return "success" if code == 0 else "failed"
    if "terminal" in tool.lower() or tool.lower() in {"bash", "exec", "execute_bash"}:
        return "unknown"
    if result.get("is_error") is False or result.get("isError") is False:
        return "success"
    return "unknown"


def workflow_action(payload):
    """Recognize direct workflow commands only. Never retain command text."""
    if not isinstance(payload, dict):
        return {}
    command = payload.get("command")
    if not isinstance(command, str) or len(command) > 4096 or re.search(r"[\n;&|<>]", command):
        return {}
    try:
        parts = shlex.split(command)
    except ValueError:
        return {}
    if not parts:
        return {}
    exe = Path(parts[0]).name
    if exe in {"python", "python3", "python.exe"} and len(parts) >= 3:
        script = parts[1].replace("\\", "/")
        if script in {"$REVIEW", "${REVIEW}"} or script.endswith("/agent-run-review/scripts/review.py"):
            return {"review_operation": True}
    if exe in {"dagu", "dagu.exe"} and "start" in parts:
        target = Path(parts[-1]).name
        if target == "dagu-compare-benchmark.yaml":
            return {"step": "4.4", "operation": "launch"}
        if re.fullmatch(r"dagu-(?:nv|tsm)-[\w.-]*serve[\w.-]*\.yaml", target):
            return {"step": "2.0", "operation": "launch", "side": target.split("-")[1]}
    if exe in {"python", "python3", "python.exe"} and len(parts) >= 5:
        if Path(parts[1]).name == "adapt_gate.py" and parts[2] == "verify" and "--step" in parts:
            index = parts.index("--step") + 1
            if index < len(parts) and re.fullmatch(r"[0-4](?:\.\d+[a-z]?)?", parts[index]):
                return {"step": parts[index], "operation": "verify"}
    return {}


def api_event(event):
    if not isinstance(event, dict):
        raise ValueError("事件不是 JSON 对象")
    kind = event.get("kind") or event.get("type")
    if kind not in {"MessageEvent", "ActionEvent", "ObservationEvent", "UserRejectObservation",
                    "AgentErrorEvent", "ConversationErrorEvent"}:
        return []
    eid = identifier(event.get("id"))
    if not eid or not event.get("timestamp"):
        raise ValueError("可识别的会话事件缺少 id 或 timestamp，无法安全归属运行")
    ts = utc(event["timestamp"])
    tool = identifier(event.get("tool_name")) or "unknown-tool"
    ref = identifier(event.get("tool_call_id"))
    if kind == "MessageEvent":
        skills = event.get("activated_skills") or []
        return [(eid + "/" + name, ts, "skill", name, eid, "activated", {})
                for name in skills if identifier(name)]
    if kind == "ActionEvent":
        return [(eid, ts, "call", tool, ref or eid, "", workflow_action(event.get("action")))]
    if kind == "ConversationErrorEvent" or (kind == "AgentErrorEvent" and not ref):
        return [(eid, ts, "error", kind, "", "failed", {})]
    status = {"UserRejectObservation": "rejected", "AgentErrorEvent": "failed"}.get(kind)
    return [(eid, ts, "result", tool, ref or identifier(event.get("action_id")),
             status or outcome(event.get("observation"), tool), {})]


def hook_event(data):
    event = data.get("event_type") or data.get("hook_event_name")
    tool = identifier(data.get("tool_name")) or "unknown-tool"
    ref = identifier(data.get("tool_use_id") or data.get("tool_call_id"))
    eid = event + "/" + ref if ref else str(uuid.uuid4())
    ts = utc()
    if event == "PreToolUse":
        return eid, ts, "call", tool, ref, "", workflow_action(data.get("tool_input"))
    if event == "PostToolUse":
        return (eid, ts, "result", tool, ref, outcome(data.get("tool_response"), tool),
                workflow_action(data.get("tool_input")))
    if event in {"SessionStart", "Stop", "SessionEnd"}:
        return eid, ts, "lifecycle", event, "", "", {}
    raise ValueError("未知 hook 事件")


def page_items(page):
    if isinstance(page, list):
        return page, None
    if isinstance(page, dict):
        for key in ("items", "events"):
            if isinstance(page.get(key), list):
                return page[key], page.get("next_page_id")
    raise ValueError("会话事件响应缺少 items/events 数组")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_pages(base, cid, since, until, deadline=None):
    url = urlsplit(base)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("--server 应为 Agent Server 基地址")
    key = next((os.environ[k] for k in ("SESSION_API_KEY", "OH_SESSION_API_KEYS_0",
                                        "LOCAL_BACKEND_API_KEY") if os.environ.get(k)), "")
    # Use the sandbox's local key file only for its loopback server.
    if not key and url.hostname in {"127.0.0.1", "localhost", "::1"}:
        keyfile = Path.home() / ".openhands/agent-canvas/api-key.txt"
        if keyfile.is_file():
            key = keyfile.read_text().strip()
    endpoint = base.rstrip("/") + "/api/conversations/" + quote(cid, safe="") + "/events/search"
    opener = build_opener(NoRedirect)
    query = {"limit": 100, "timestamp__lt": until}
    if since:
        query["timestamp__gte"] = since
    seen = set()
    while True:
        timeout = 15 if deadline is None else min(15, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("自动同步时间已到，可用 sync 继续")
        headers = {"X-Session-API-Key": key} if key else {}
        req = Request(endpoint + "?" + urlencode(query), headers=headers)
        with opener.open(req, timeout=timeout) as resp:
            page = json.load(resp)
        rows, token = page_items(page)
        yield rows
        if not token:
            return
        if not isinstance(token, str) or token in seen:
            raise ValueError("分页游标无效或重复，未提交本次同步")
        seen.add(token)
        query["page_id"] = token
