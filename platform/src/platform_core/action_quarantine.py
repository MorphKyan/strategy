"""Hold disputed financial terms until their own event is affirmatively reconciled."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from .storage import write_json


def _path(root, kind, code, day):
    key = sha256(f"{kind}/{code}/{day}".encode()).hexdigest()
    return Path(root) / "quarantine" / "corporate_actions" / "open" / f"{key}.json"


def hold(root, kind, code, day, message):
    write_json(_path(root, kind, code, day), {
        "kind": kind, "code": str(code), "day": str(day), "reason": message,
    })


def resolved(root, kind, code, day):
    # Only the actively blocking pointer is retired. The original captured
    # evidence remains stored separately in the immutable quarantine archive.
    _path(root, kind, code, day).unlink(missing_ok=True)


def check(root, code, overrides=None):
    directory = Path(root) / "quarantine" / "corporate_actions" / "open"
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        entry = json.loads(path.read_text(encoding="utf-8"))
        kind = entry["kind"]
        if kind not in {"dividends", "splits"}:
            raise ValueError("Invalid corporate-action hold; review quarantine")
        override = (overrides or {}).get(kind)
        alternate = override and Path(override).resolve() != (Path(root) / f"platform_{kind}.csv").resolve()
        if str(code) == entry["code"] and not alternate:
            raise ValueError(f"{code} {entry['day']} {kind} 有未解决的经济条款冲突：{entry['reason']}")
