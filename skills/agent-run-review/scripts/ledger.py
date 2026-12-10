"""Run identity, conversation windows and observable event storage."""
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path


def utc(value=None):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def data_home():
    return Path(os.environ.get("AGENT_RUN_REVIEW_HOME") or Path.home() / ".agent-run-review").resolve()


def connect(home):
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(home / "runs.sqlite3", timeout=8)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY, created TEXT NOT NULL, tag TEXT, expected TEXT,
            version TEXT, revision TEXT, benchmark TEXT, model_type TEXT);
        CREATE TABLE IF NOT EXISTS windows (
            cid TEXT NOT NULL, since TEXT NOT NULL, until TEXT, run TEXT NOT NULL,
            api_until TEXT, file_until TEXT, PRIMARY KEY(cid,since));
        CREATE UNIQUE INDEX IF NOT EXISTS active_window ON windows(cid) WHERE until IS NULL;
        CREATE TABLE IF NOT EXISTS events (
            run TEXT NOT NULL, cid TEXT NOT NULL, source TEXT NOT NULL, id TEXT NOT NULL,
            ts TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, ref TEXT NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(run,cid,source,id));
    """)
    if "file_until" not in {row["name"] for row in db.execute("PRAGMA table_info(windows)")}:
        db.execute("ALTER TABLE windows ADD COLUMN file_until TEXT")
    if "model_type" not in {row["name"] for row in db.execute("PRAGMA table_info(runs)")}:
        db.execute("ALTER TABLE runs ADD COLUMN model_type TEXT")
    return db


def active_run(db, cid, fresh=False, resume=None):
    if not cid or not cid.strip():
        raise ValueError("请指定 --cid 或设置 OPENHANDS_SESSION_ID")
    old = db.execute("SELECT run FROM windows WHERE cid=? AND until IS NULL", (cid,)).fetchone()
    if old and not fresh and (not resume or resume == old["run"]):
        return old["run"]
    stamp = utc()
    if resume:
        if not db.execute("SELECT 1 FROM runs WHERE id=?", (resume,)).fetchone():
            raise ValueError("要续接的 run ID 不存在")
        run = resume
    else:
        run = str(uuid.uuid4())
        db.execute("INSERT INTO runs(id,created) VALUES (?,?)", (run, stamp))
    if old:
        db.execute("UPDATE windows SET until=? WHERE cid=? AND until IS NULL", (stamp, cid))
    db.execute("INSERT INTO windows(cid,since,run) VALUES (?,?,?)", (cid, stamp if old else "", run))
    return run


def add(db, run, cid, source, eid, ts, kind, name="", ref="", status="", detail=None):
    db.execute("""INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(run,cid,source,id) DO NOTHING""",
               (run, cid, source, eid, ts, kind, name, ref, status,
                json.dumps(detail or {}, ensure_ascii=False)))


def atomic_write(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False, newline="\n") as out:
        temp = Path(out.name)
        try:
            out.write(contents)
        except BaseException:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
