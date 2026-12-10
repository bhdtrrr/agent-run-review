"""Compute metrics from observable attempts and verification results."""
from collections import Counter, defaultdict
import json

from ledger import atomic_write, utc


PREREQUISITES = {
    "2.0": ("1.6",),
    "2.4": ("2.0b", "2.2"),
    "4.4": ("2.0b", "4.1", "4.2"),
}
STATUSES = ("success", "failed", "rejected", "unknown")


def percentage(n, d):
    return round(100 * n / d, 1) if d else None


def tool_metrics(events):
    # An OpenHands hook may omit the call ID. In this case count observed results
    # by tool and show unmatched starts as unknown; never invent a call pairing.
    paired = {}
    anonymous_starts = Counter()
    totals = defaultdict(Counter)
    for event in events:
        tool = event["name"]
        if event["ref"]:
            key = (event["cid"], event["source"], event["ref"])
            if event["kind"] == "result" or key not in paired:
                if tool == "unknown-tool" and key in paired:
                    tool = paired[key][0]
                paired[key] = (tool, event["status"] or "unknown")
        elif event["kind"] == "call":
            anonymous_starts[(event["cid"], tool)] += 1
        else:
            totals[(event["cid"], tool)][event["status"]] += 1
    for key, starts in anonymous_starts.items():
        totals[key]["unknown"] += max(0, starts - sum(totals[key].values()))
    for (cid, _, _), (tool, status) in paired.items():
        totals[(cid, tool)][status] += 1
    by_tool = defaultdict(Counter)
    for (_, tool), counts in totals.items():
        by_tool[tool].update(counts)
    return {tool: {**{k: counts[k] for k in STATUSES},
                   "success_pct": percentage(counts["success"], counts["success"] + counts["failed"])}
            for tool, counts in sorted(by_tool.items())}


def observations(events, selected):
    actions_by_ref = {}
    for e in events:
        if e["source"] == "manual":
            yield e["ts"], e["name"], e["status"], e["ref"], e["source"], e["id"], e["detail"]
            continue
        if e["kind"] not in {"call", "result"} or (e["cid"], e["source"], e["id"]) not in selected:
            continue
        key = (e["cid"], e["source"], e["ref"])
        info = e["detail"]
        if e["kind"] == "call" and e["ref"]:
            actions_by_ref[key] = info
        if e["kind"] == "result" and not info and e["ref"]:
            info = actions_by_ref.get(key, {})
        step, op = info.get("step"), info.get("operation")
        if not step:
            continue
        if op == "launch" and e["kind"] == "call":
            yield e["ts"], step, "start", e["ref"] or e["id"], "observed-launch", e["id"], {"side":info.get("side", "shared")}
        if op == "verify" and e["kind"] == "result" and e["status"] in {"success", "failed"}:
            # verify exits nonzero on either failure or skip. Only a zero proves pass.
            state = "pass" if e["status"] == "success" else "unverified"
            yield e["ts"], step, state, e["ref"] or e["id"], "gate-check", e["id"], {}


def prerequisite_status(prior, step, side):
    sides = ("nv", "tsm") if side == "shared" else (side,)
    latest = []
    for target in sides:
        candidates = [prior[k] for k in ((step, target), (step, "shared")) if k in prior]
        latest.append(max(candidates, key=lambda x: x["time"]) if candidates else {})
    states = [item.get("state") for item in latest]
    if "fail" in states:
        verdict = "violation"
    elif all(state == "pass" for state in states):
        verdict = "met"
    else:
        verdict = "unknown"
    return verdict, sorted({item["event_id"] for item in latest if item})


def generate(db, home, run):
    record = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
    if not record:
        raise ValueError("run ID 不存在")
    windows = [dict(w) for w in db.execute("SELECT * FROM windows WHERE run=? ORDER BY since", (run,))]
    events = []
    for row in db.execute("SELECT * FROM events WHERE run=? ORDER BY ts,rowid", (run,)):
        item = dict(row)
        item["detail"] = json.loads(item["detail"])
        events.append(item)
    tools = []
    coverage = []
    for w in windows:
        items = [e for e in events if e["cid"] == w["cid"] and e["ts"] >= w["since"]
                 and (not w["until"] or e["ts"] < w["until"]) and e["kind"] in {"call", "result"}]
        hooks = [e for e in items if e["source"] == "hook"]
        cutoff = max(w["api_until"] or "", w["file_until"] or "") or None
        snapshot_tools = [e for e in items if e["source"] == "api" and (not cutoff or e["ts"] < cutoff)]
        if cutoff and (snapshot_tools or not hooks):
            # No double counting across the snapshot boundary for in-flight calls.
            # The next sync will pair results arriving after the cutoff.
            tools.extend(snapshot_tools)
            source = "API snapshot" if cutoff == w["api_until"] else "file snapshot"
        elif hooks:
            tools.extend(hooks)
            source = "hooks (no tool evidence in snapshot)" if cutoff else "hooks"
        else:
            tools.extend(e for e in items if e["source"] == "api")
            source = "import" if items else "unknown"
        newer_hooks = sum(1 for e in hooks if cutoff and e["ts"] >= cutoff)
        coverage.append({"conversation_id": w["cid"], "source": source, "through": cutoff,
                         "hook_events_after_snapshot": newer_hooks})
    review_calls = {(e["cid"], e["source"], e["ref"]) for e in tools if e["ref"]
                    and e["detail"].get("review_operation")}
    tools = [e for e in tools if not e["detail"].get("review_operation")
             and (e["cid"], e["source"], e["ref"]) not in review_calls]
    selected = {(e["cid"], e["source"], e["id"]) for e in tools}
    skills = Counter(e["name"] for e in events if e["kind"] == "skill")
    steps = []
    checks = []
    prior = {}
    manual = defaultdict(dict)
    interventions = []
    for stamp, step, state, attempt, origin, eid, detail in observations(events, selected):
        side = detail.get("side", "shared")
        item = {"time": stamp, "step": step, "side": side, "state": state, "attempt": attempt, "source": origin,
                "event_id": eid, **detail}
        steps.append(item)
        if state == "start":
            required = PREREQUISITES.get(step, ())
            if step == "2.4" and record["model_type"] == "vlm":
                required += ("2.1a:image",)
            for prerequisite in required:
                verdict, refs = prerequisite_status(prior, prerequisite, side)
                checks.append({"step": step, "side": side, "requires": prerequisite, "status": verdict,
                               "event_id": eid, "prior_events": refs})
        if state in {"start", "pass", "fail", "skip", "unverified"}:
            prior[(step, side)] = item
            if detail.get("image_smoke"):
                prior[("2.1a:image", side)] = item
        if origin == "manual" and state in {"start", "pass", "fail", "skip"}:
            manual[(step, side)][attempt] = state
        if state == "human":
            interventions.append(item)
    first = [next(iter(attempts.values())) for attempts in manual.values()]
    stats = {"first_pass": first.count("pass"), "first_decided": sum(s in {"pass","fail"} for s in first),
             "retries": sum(len(a)-1 for a in manual.values()), "human_interventions": len(interventions)}
    expected = record["expected"]
    result = {"run": dict(record), "generated_at": utc(), "coverage": coverage, "skills": dict(skills),
              "expected_skill_evidence": "observed" if expected and skills[expected] else "unknown",
              "tools": tool_metrics(tools), "attempt_metrics": stats, "steps": steps,
              "collection_notes": [{"conversation_id":e["cid"], "time":e["ts"], "status":e["status"]}
                                   for e in events if e["kind"] == "collection"],
              "prerequisites": checks, "conversation_errors": [e["id"] for e in events if e["kind"] == "error"]}
    out = home / "runs" / run
    atomic_write(out / "timeline.jsonl", "".join(json.dumps(
        {key: e[key] for key in ("ts", "cid", "source", "id", "kind", "name", "ref", "status", "detail")},
        ensure_ascii=False) + "\n" for e in events))
    atomic_write(out / "summary.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    atomic_write(out / "summary.md", markdown(result))
    return result


def cell(value):
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def markdown(r):
    run, stats = r["run"], r["attempt_metrics"]
    lines = ["# Agent 运行复盘", "", f"Run ID \x60{run['id']}\x60", "",
             f"适配实例 {cell(run['tag'] or '未绑定')} · 目标版本 {cell(run['version'] or '未知')} · "
             f"commit {cell(run['revision'] or '未知')}", "",
             f"Benchmark 关联路径：{cell(run['benchmark'] or '未关联')}", "", "## 数据来源", ""]
    for w in r["coverage"]:
        lines.append(f"- {cell(w['conversation_id'])} · {w['source']} · 快照截止 {w['through'] or '—'}"
                     f" · 快照之后的工具 hook 事件 {w['hook_events_after_snapshot']}")
    if r["collection_notes"]:
        last = r["collection_notes"][-1]
        lines.append(f"- 最近一次后台采集提示：{last['time']} · {last['status']}（可用 sync 重新获取）")
    lines += ["", "## Skill 与工具", "",
              "观测到的 skill 激活：" + (", ".join(f"{k} × {v}" for k,v in r["skills"].items()) or "未知"),
              f"预期 skill：{cell(run['expected'] or '未指定')} · 激活证据：{r['expected_skill_evidence']}", "",
              "| 工具 | 成功 | 失败 | 拒绝 | 未知 | 成功率 |", "|---|---:|---:|---:|---:|---:|"]
    for tool, m in r["tools"].items():
        pct = "—" if m["success_pct"] is None else f"{m['success_pct']}%"
        lines.append(f"| {cell(tool)} | {m['success']} | {m['failed']} | {m['rejected']} | {m['unknown']} | {pct} |")
    lines += ["", "## 步骤与返工", "",
              f"显式记录的首次通过 {stats['first_pass']}/{stats['first_decided']}（已知结果），"
              f"重试 {stats['retries']} 次，人工介入 {stats['human_interventions']} 次。", ""]
    for s in r["steps"]:
        detail = " · ".join(cell(s[k]) for k in ("issue","fix","evidence") if s.get(k))
        lines.append(f"- {s['time']} · {cell(s['step'])} · {s['side']} · {s['state']} · {s['source']} {detail}")
    lines += ["", "## 前置条件检查", ""]
    for c in r["prerequisites"]:
        lines.append(f"- 步骤 {c['step']} 需要 {c['requires']} · {c['status']} · 证据 {cell(c['event_id'])}")
    if not r["prerequisites"]:
        lines.append("尚无可核验的步骤启动记录。")
    return "\n".join(lines) + "\n"
