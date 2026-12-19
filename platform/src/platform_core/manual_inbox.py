"""Local SQLite inbox. Preview never authorizes account writes; only worker drains confirmed rows."""
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

import yaml

from .live import LivePortfolio
from .live_manual_trade import Trade, record_confirmed
from .live_publication import AccountConflict, writer

ROOT = Path(__file__).resolve().parents[2]


def enabled():
    return os.name == "posix" and os.getenv("TM_STRATEGY_WRITE") == "1"


def account(config=None, portfolio=None):
    config = config or os.environ["LIVE_CONFIG"]
    portfolio = portfolio or os.environ["LIVE_PORTFOLIO"]
    return LivePortfolio(portfolio, yaml.safe_load((ROOT / config).read_text(encoding="utf8")))


@contextmanager
def database():
    folder = Path(os.environ.get("TM_STRATEGY_INBOX", "/app/manual-inbox"))
    if not folder.is_absolute() or not folder.is_dir():
        raise RuntimeError("请配置独立的本地请求目录")
    with closing(sqlite3.connect(folder / "requests.sqlite")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=EXTRA")
        db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY, portfolio TEXT NOT NULL, trade TEXT NOT NULL, base TEXT NOT NULL,
            result TEXT NOT NULL, expires INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '')""")
        yield db


def draft(p, trade, summary):
    uid = secrets.token_hex(16)
    now = int(time.time())
    with database() as db:
        db.execute("DELETE FROM requests WHERE status='draft' AND expires < ?", (now,))
        db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,'draft','')", (
            uid, p.portfolio_id, json.dumps(asdict(trade)), summary["revision"], summary["result_revision"], now + 600))
    return uid


def confirm(portfolio, uid):
    with database() as db:
        db.execute("UPDATE requests SET status='pending' WHERE portfolio=? AND id=? AND status='draft' AND expires>=?",
                   (portfolio, uid, int(time.time())))
        row = db.execute("SELECT status, reason FROM requests WHERE portfolio=? AND id=?", (portfolio, uid)).fetchone()
        if not row or row["status"] == "draft":
            raise AccountConflict("预览不存在或已过期，请重新预览")
        return dict(row, id=uid)


def recent(portfolio):
    with database() as db:
        return [dict(id=r["id"], status=r["status"], reason=r["reason"], trade=json.loads(r["trade"]))
                for r in db.execute("SELECT * FROM requests WHERE portfolio=? AND status!='draft' ORDER BY rowid DESC LIMIT 50", (portfolio,))]


def drain(p):
    with database() as db:
        pending = list(db.execute("SELECT * FROM requests WHERE portfolio=? AND status='pending' ORDER BY rowid", (p.portfolio_id,)))
    for r in pending:
        # Recovery failures must remain pending. Never mistake an interrupted publish for rejection.
        with writer(p.portfolio_dir):
            try:
                record_confirmed(p, r["id"], Trade(**json.loads(r["trade"])), r["base"], r["result"])
            except ValueError as exc:
                from .live_publication import JOURNAL
                with closing(sqlite3.connect((p.portfolio_dir / JOURNAL).resolve().as_uri()+"?mode=ro", uri=True)) as receipts:
                    if receipts.execute("SELECT 1 FROM receipts WHERE id=?", (r["id"],)).fetchone():
                        raise
                status, reason = "rejected", f"{exc}；请核对后重新预览"
            else:
                status, reason = "applied", ""
            with database() as db:
                db.execute("UPDATE requests SET status=?, reason=? WHERE id=? AND status='pending'", (status, reason, r["id"]))
