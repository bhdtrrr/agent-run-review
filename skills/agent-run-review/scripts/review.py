#!/usr/bin/env python3
"""Raisa agent-run-review plugin. Python 3.9+ standard library."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta
from urllib.error import URLError

from collect import api_event, api_pages, hook_event, page_items
from ledger import active_run, add, atomic_write, connect, data_home, utc
from report import cell, generate


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="host lifecycle hook (JSON on stdin)")
    init = sub.add_parser("start", help="bind an adaptation run and its target version")
    group = init.add_mutually_exclusive_group()
    group.add_argument("--new", action="store_true", help="start another task in this conversation")
    group.add_argument("--resume", metavar="RUN", help="continue an existing run in this conversation")
    for flag in ("tag", "expected", "version", "revision", "benchmark"):
        init.add_argument("--" + flag)
    init.add_argument("--model-type", choices=["dense", "moe", "thinking", "vlm"])
    step = sub.add_parser("step", help="record an attempt or an intervention")
    step.add_argument("step", help="operator-adapt step such as 2.1a")
    step.add_argument("state", choices=["start", "pass", "fail", "skip", "human"])
    step.add_argument("--attempt", required=True, help="stable label across one attempt, new label on retry")
    step.add_argument("--issue")
    step.add_argument("--fix")
    step.add_argument("--evidence")
    step.add_argument("--side", choices=["shared", "nv", "tsm"], default="shared")
    step.add_argument("--image-smoke", action="store_true", help="observed a VLM image smoke test")
    step.add_argument("--event-id", help="unique id for multiple interventions within one attempt")
    sync = sub.add_parser("sync", help="read events for a single conversation")
    source = sync.add_mutually_exclusive_group()
    source.add_argument("--server", default=os.environ.get("AGENT_RUN_REVIEW_SERVER", "http://localhost:8001"),
                        help="agent-server base URL")
    source.add_argument("--file", type=Path, help="JSON export for the specified conversation")
    sync.add_argument("--run", help="sync a previous run of this conversation")
    for cmd in (init, step, sync):
        cmd.add_argument("--cid", default=os.environ.get("OPENHANDS_SESSION_ID"))
    report = sub.add_parser("report", help="generate Markdown and JSON without network access")
    report.add_argument("--run")
    report.add_argument("--cid", default=os.environ.get("OPENHANDS_SESSION_ID"))
    sub.add_parser("list", help="list local runs")
    sub.add_parser("rollup", help="group observed problems and metrics by target version and revision")
    return p


def record_step(db, run, args):
    if not re.fullmatch(r"[0-4](?:\.\d+[a-z]?)?", args.step):
        raise ValueError("步骤编号格式应类似 2.1a")
    if not re.fullmatch(r"[\w.-]{1,100}", args.attempt):
        raise ValueError("--attempt 应为简短的尝试标识")
    eid = args.event_id or f"{args.side}/{args.step}/{args.attempt}/{args.state}"
    detail = {k: getattr(args,k) for k in ("issue", "fix", "evidence") if getattr(args,k)}
    detail["side"] = args.side
    if args.image_smoke:
        if args.step != "2.1a" or args.state not in {"pass", "fail"} or not args.evidence:
            raise ValueError("--image-smoke 需要步骤 2.1a 的 pass/fail 和 --evidence")
        detail["image_smoke"] = True
    old = db.execute("SELECT * FROM events WHERE run=? AND cid=? AND source='manual' AND id=?",
                     (run, args.cid, eid)).fetchone()
    if old:
        if (old["name"], old["ref"], old["status"], json.loads(old["detail"])) != (
                args.step, args.attempt, args.state, detail):
            raise ValueError("此事件已记录且内容不同，请核实 attempt 或 event-id")
        return
    if args.state in {"pass", "fail", "skip", "start"}:
        closed = db.execute("""SELECT detail FROM events WHERE run=? AND source='manual' AND name=?
            AND ref=? AND status IN ('pass','fail','skip')""", (run, args.step, args.attempt))
        if any(json.loads(row["detail"]).get("side", "shared") == args.side for row in closed):
            raise ValueError("该 attempt 已有终态，重试请使用新 attempt")
    add(db, run, args.cid, "manual", eid, utc(), "step", args.step, args.attempt, args.state, detail)


def sync_events(db, home, args, deadline=None):
    if not args.cid:
        raise ValueError("同步需要指定 --cid")
    with db:
        db.execute("BEGIN IMMEDIATE")
        run = args.run or active_run(db, args.cid)
        windows = db.execute("SELECT since,until FROM windows WHERE cid=? AND run=? ORDER BY since",
                             (args.cid, run)).fetchall()
    if not windows:
        raise ValueError("这个 conversation 不属于指定 run")
    captured = utc()
    fetched_windows = {w["since"] for w in windows}
    records = []
    file_cutoffs = {}
    for w in windows:
        until = min(w["until"] or captured, captured)
        if args.file:
            with args.file.open(encoding="utf-8-sig") as file:
                payload = json.load(file)
            if isinstance(payload, dict) and payload.get("conversation_id") not in {None, args.cid}:
                raise ValueError("导出文件的 conversation_id 与 --cid 不一致")
            items, next_page = page_items(payload)
            if next_page:
                raise ValueError("文件只含一页，请导出完整数组或改用 --server")
            pages = [items]
        else:
            pages = api_pages(args.server, args.cid, w["since"], until, deadline)
        for page in pages:
            for event in page:
                if isinstance(event, dict) and event.get("conversation_id") not in {None, args.cid}:
                    raise ValueError("事件的 conversation_id 与 --cid 不一致")
                if args.file and isinstance(event, dict) and event.get("timestamp"):
                    stamp = utc(event["timestamp"])
                    if w["since"] <= stamp < until:
                        end = (datetime.fromisoformat(stamp) + timedelta(microseconds=1)).isoformat(timespec="microseconds")
                        file_cutoffs[w["since"]] = max(file_cutoffs.get(w["since"], ""), end)
                for row in api_event(event):
                    if w["since"] <= row[1] < until:
                        records.append(row)
    with db:
        db.execute("BEGIN IMMEDIATE")
        # A new run may have started during pagination. Respect its boundary.
        windows = db.execute("SELECT since,until FROM windows WHERE cid=? AND run=?", (args.cid, run)).fetchall()
        for row in records:
            if any(w["since"] <= row[1] < (w["until"] or captured) for w in windows):
                add(db, run, args.cid, "api", *row)
        if not args.file:
            for w in windows:
                stop = min(w["until"] or captured, captured)
                if w["since"] in fetched_windows and w["since"] < stop:
                    db.execute("""UPDATE windows SET api_until=max(coalesce(api_until,''),?)
                                WHERE cid=? AND since=?""", (stop, args.cid, w["since"]))
        else:
            for since, stop in file_cutoffs.items():
                db.execute("""UPDATE windows SET file_until=max(coalesce(file_until,''),?)
                            WHERE cid=? AND since=?""", (stop, args.cid, since))
        generate(db, home, run)
    return run


def rollup(db, home):
    groups = {}
    seen_issues = set()
    for row in db.execute("SELECT id FROM runs ORDER BY created"):
        r = generate(db, home, row["id"])
        record = r["run"]
        if not record["tag"] and not record["expected"] and not r["steps"]:
            continue
        key = (record["expected"], record["version"], record["revision"])
        g = groups.setdefault(key, {"runs": 0, "first_pass": 0, "first_decided": 0, "retries": 0,
                                     "human_interventions": 0, "observed_skill_runs": 0,
                                     "prerequisite_checks": Counter(), "issues": {}})
        g["runs"] += 1
        g["observed_skill_runs"] += r["expected_skill_evidence"] == "observed"
        for k, v in r["attempt_metrics"].items():
            g[k] += v
        g["prerequisite_checks"].update(c["status"] for c in r["prerequisites"])
        for step in r["steps"]:
            if step.get("issue"):
                issue_key = step["step"] + " / " + step["issue"]
                issue = g["issues"].setdefault(issue_key, {"runs": [], "occurrences": 0, "fixes": []})
                incident = (record["id"], step["step"], step.get("side"), step["attempt"], step["issue"])
                if incident not in seen_issues:
                    issue["occurrences"] += 1
                    seen_issues.add(incident)
                if record["id"] not in issue["runs"]:
                    issue["runs"].append(record["id"])
                if step.get("fix") and step["fix"] not in issue["fixes"]:
                    issue["fixes"].append(step["fix"])
    result = [{"expected": k[0], "version": k[1], "revision": k[2], **g} for k,g in groups.items()]
    atomic_write(home / "rollup.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    lines = ["# 插件运行汇总", "", "按预期 skill、目标插件版本及 commit 分组。", ""]
    for g in result:
        lines += [f"## {cell(g['expected'] or '未指定 skill')} · {cell(g['version'] or '版本未知')} · "
                  f"{cell(g['revision'] or 'commit 未登记')}", "",
                  f"运行 {g['runs']} 次，有激活证据 {g['observed_skill_runs']} 次；"
                  f"首次通过 {g['first_pass']}/{g['first_decided']}，重试 {g['retries']}，"
                  f"人工介入 {g['human_interventions']}。", "",
                  "| 步骤及现象 | 涉及运行数 | 发生次数 | 修法与运行证据 |", "|---|---:|---:|---|"]
        for issue, counts in sorted(g["issues"].items(), key=lambda x: -len(x[1]["runs"])):
            links = " ".join(f"[{run[:8]}](runs/{run}/summary.md)" for run in counts["runs"])
            lines.append(f"| {cell(issue)} | {len(counts['runs'])} | {counts['occurrences']} | "
                         f"{cell(' / '.join(counts['fixes']))} {links} |")
        lines.append("")
    if not result:
        lines.append("尚无已绑定适配信息或步骤证据的运行。")
    path = home / "rollup.md"
    atomic_write(path, "\n".join(lines) + "\n")
    return path


def handle_hook(db, home):
    data = json.load(sys.stdin)
    cid = data.get("session_id") or os.environ.get("OPENHANDS_SESSION_ID")
    row = hook_event(data)
    closing = row[2] == "lifecycle" and row[3] in {"Stop", "SessionEnd"}
    with db:
        db.execute("BEGIN IMMEDIATE")
        run = active_run(db, cid)
        add(db, run, cid, "hook", *row)
        if closing:
            generate(db, home, run)
    if closing and os.environ.get("AGENT_RUN_REVIEW_AUTO_SYNC", "1") != "0":
        args = argparse.Namespace(cid=cid, run=run, file=None,
                                  server=os.environ.get("AGENT_RUN_REVIEW_SERVER", "http://localhost:8001"))
        try:
            sync_events(db, home, args, deadline=time.monotonic() + 5)
        except (ValueError, OSError) as exc:
            with db:
                db.execute("BEGIN IMMEDIATE")
                status = f"API unavailable ({type(exc).__name__})"
                add(db, run, cid, "hook", str(uuid.uuid4()), utc(), "collection", "sync", "", status)
                generate(db, home, run)


def main():
    args = parser().parse_args()
    home = data_home()
    db = connect(home)
    try:
        if args.command == "hook":
            handle_hook(db, home)
            return
        if args.command == "sync":
            run = sync_events(db, home, args)
            print(home / "runs" / run / "summary.md")
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            if args.command == "list":
                for row in db.execute("""SELECT runs.id,tag,version,cid,since FROM runs JOIN windows
                                        ON runs.id=windows.run ORDER BY created DESC"""):
                    print(json.dumps(dict(row), ensure_ascii=False))
                return
            if args.command == "rollup":
                print(rollup(db, home))
                return
            if args.command == "start":
                run = active_run(db, args.cid, args.new, args.resume)
                for key in ("tag","expected","version","revision","benchmark","model_type"):
                    value = getattr(args, key)
                    if value:
                        db.execute(f"UPDATE runs SET {key}=? WHERE id=?", (value, run))
                print(run)
            elif args.command == "step":
                run = active_run(db, args.cid)
                record_step(db, run, args)
                print(run)
            elif args.command == "report":
                run = args.run or active_run(db, args.cid)
                generate(db, home, run)
                print(home / "runs" / run / "summary.md")
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, URLError, sqlite3.Error) as exc:
        print(f"agent-run-review: {exc}", file=sys.stderr)
        sys.exit(1)
