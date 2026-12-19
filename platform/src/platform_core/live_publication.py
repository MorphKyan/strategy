"""Worker-side publication of an existing live account's three accounting files.

A persistent intent is committed before the first replace. Cooperating readers
hold a shared directory lock or fail closed. Ad hoc readers of independent
legacy files have no snapshot isolation.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import threading
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path

FILES = ("portfolio_state.json", "execution_ledger.csv", "real_nav.csv")
_LOCAL = threading.local()
JOURNAL = ".live-publication.sqlite"


class AccountConflict(ValueError):
    """Account changed since preview or outside a cooperating writer."""


def image(folder):
    return {name: (folder / name).read_bytes() for name in FILES}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def revision(files):
    return digest("".join(digest(files[n]) for n in FILES).encode())


@contextmanager
def _directory_lock(folder, *, shared=False):
    if os.name == "posix":
        import fcntl
        # The directory inode does not change when any member is replaced.
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, (fcntl.LOCK_SH | fcntl.LOCK_NB) if shared else fcntl.LOCK_EX)
            except BlockingIOError as exc:
                raise AccountConflict("实盘账户正在写入，请稍后刷新") from exc
            yield
        finally:
            os.close(fd)
    else:
        # Existing Windows CLI paths still serialize, without requiring POSIX.
        with closing(sqlite3.connect(folder.with_name(f".{folder.name}.writer.sqlite"), timeout=60)) as db:
            db.execute("BEGIN IMMEDIATE")
            yield


@contextmanager
def read_view(folder):
    """Shared, read-only guard. Never attempt repairs from the dashboard."""
    folder = Path(folder).resolve()
    if getattr(_LOCAL, "pid", None) == os.getpid() and folder in _LOCAL.held:
        yield  # Same-thread cycle already holds the stronger writer lock.
        return
    if os.name != "posix":
        # Manual publisher is unavailable here; never open a lock DB from a
        # read-only dashboard. Refuse a journal copied from another system.
        if (folder / JOURNAL).exists():
            raise AccountConflict("此系统不支持一致账本读取")
        yield
        return
    with _directory_lock(folder, shared=True):
        journal = folder / JOURNAL
        if journal.exists():
            try:
                with closing(sqlite3.connect(journal.as_uri()+"?mode=ro", uri=True)) as db:
                    pending = db.execute("SELECT 1 FROM receipts WHERE applied=0 LIMIT 1").fetchone()
            except sqlite3.DatabaseError as exc:
                raise AccountConflict("发布日志需由写者检查，暂不提供账本快照") from exc
            if pending:
                raise AccountConflict("上次发布尚待恢复，暂不提供账本快照")
        yield


def snapshot(folder):
    with read_view(folder):
        return image(folder)


@contextmanager
def writer(folder):
    """Same lock for daily cycle, direct CLI and the future inbox worker.

    An OS-backed lock excludes independent processes/threads;
    recursion only reuses the current thread's lock for the same portfolio.
    """
    folder = Path(folder).resolve()
    held = getattr(_LOCAL, "held", None)
    if held is None or getattr(_LOCAL, "pid", None) != os.getpid():
        held = _LOCAL.held = set()
        _LOCAL.pid = os.getpid()
    if folder in held:
        yield
        return
    folder.mkdir(exist_ok=True, parents=True)
    with _directory_lock(folder):
        held.add(folder)
        try:
            if (folder / JOURNAL).exists():
                with closing(_open_journal(folder)) as journal:
                    _recover(folder, journal)
            yield
        finally:
            held.remove(folder)


def serialized(fn):
    @wraps(fn)
    def run(self, *args, **kwargs):
        with writer(self.portfolio_dir):
            return fn(self, *args, **kwargs)
    return run


def _open_journal(folder):
    db = sqlite3.connect(folder / JOURNAL)
    db.execute("PRAGMA synchronous=EXTRA")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS receipts (
            id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS intents (
            id TEXT REFERENCES receipts(id), name TEXT NOT NULL, old_hash TEXT NOT NULL,
            new_contents BLOB NOT NULL, PRIMARY KEY(id,name));
    """)
    return db


def _replace(path, data):
    # Preserve existing permissions; publish leases only on local POSIX storage.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".live-stage-")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), path.stat().st_mode & 0o777)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _recover(folder, db):
    for (uid,) in db.execute("SELECT id FROM receipts WHERE applied=0").fetchall():
        entries = {n: (old, new) for n, old, new in db.execute(
            "SELECT name,old_hash,new_contents FROM intents WHERE id=?", (uid,))}
        if set(entries) != set(FILES):
            raise AccountConflict("不完整的发布意图，停止写入")
        # Check every file before the first repair; never overwrite a third version.
        current = image(folder)
        for name, (old, new) in entries.items():
            if current[name] != new and digest(current[name]) != old:
                raise AccountConflict(f"{name} 在发布期间被外部更改；停止写入并保留恢复记录")
        for name in FILES:
            if current[name] != entries[name][1]:
                if (folder / name).read_bytes() != current[name]:
                    raise AccountConflict(f"{name} 在发布期间发生变化")
                _replace(folder / name, entries[name][1])
        directory_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        if image(folder) != {name: entries[name][1] for name in FILES}:
            raise AccountConflict("发布后复核失败")
        with db:
            db.execute("DELETE FROM intents WHERE id=?", (uid,))
            db.execute("UPDATE receipts SET applied=1 WHERE id=?", (uid,))


def publish(folder, uid, fingerprint, expected, build):
    """Build only after checking the receipt. Caller binds fingerprint to all approved terms."""
    folder = Path(folder)
    if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):
        raise RuntimeError("可恢复发布需要可 fsync 的本地 POSIX 文件系统")
    with writer(folder), closing(_open_journal(folder)) as db:
        receipt = db.execute("SELECT fingerprint,applied FROM receipts WHERE id=?", (uid,)).fetchone()
        if receipt:
            if receipt != (fingerprint, 1):
                raise AccountConflict("请求编号已用于不同内容或未完成发布")
            return False
        before = image(folder)
        if revision(before) != expected:
            raise AccountConflict("账户已变更，请重新预览")
        new = build(before)
        if set(new) != set(FILES) or not all(isinstance(content, bytes) for content in new.values()):
            raise ValueError("只允许发布完整的策略账户文件组")
        if image(folder) != before:
            raise AccountConflict("预演期间账户已变更")
        with db:
            db.execute("INSERT INTO receipts(id,fingerprint) VALUES(?,?)", (uid, fingerprint))
            db.executemany("INSERT INTO intents VALUES(?,?,?,?)",
                           [(uid, name, digest(before[name]), new[name]) for name in FILES])
        _recover(folder, db)
        return True
