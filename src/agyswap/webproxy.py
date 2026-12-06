"""Optional "Web proxy" section of `list`: local usage counts and health of a gemini-web2api proxy.

Google publishes no remaining quota for the gemini.google.com web app, so this reports only what the proxy itself recorded.
Only host, port and db_path are read from the proxy's config.json (the file also holds secrets), and the accounts.cookie
column is never selected."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
from pathlib import Path

from agyswap.output import format_age
from agyswap.printer import dimmed, muted

ENV_DIR = "AGYSWAP_WEBPROXY_DIR"
H5, H24 = 5 * 3600, 24 * 3600
_ERR_MAX = 80


def proxy_dir() -> Path | None:
    env = os.environ.get(ENV_DIR)
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
    return Path(base) / "gemini-web2api" if base else None


def _trim(text) -> str | None:
    if not text:
        return None
    text = " ".join(str(text).split())
    return text if len(text) <= _ERR_MAX else text[:_ERR_MAX - 3] + "..."


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except (OSError, ValueError, OverflowError):
        return False


def _stats(db: Path, now: float) -> dict:
    # file: URI with mode=ro never creates or writes the database
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
    try:
        accts = [{"id": r[0], "label": r[1], "status": r[2], "authuser": r[3], "lastOkAt": r[4], "lastUsedAt": r[5],
                  "failCount": r[6], "lastError": _trim(r[7])}
                 for r in con.execute("SELECT id, label, status, authuser, last_ok_at, last_used_at, fail_count, last_error "
                                      "FROM accounts ORDER BY id")]

        def window(seconds: int) -> dict:
            total, ok = con.execute("SELECT COUNT(*), COALESCE(SUM(status = 200), 0) FROM requests WHERE ts >= ?",
                                    (now - seconds,)).fetchone()
            return {"total": total, "ok": ok, "failed": total - ok}

        # requested model -> what the web app reports it served (upstream_model); they differ when Google falls back
        by_model: dict[str, dict] = {}
        for m, up, n in con.execute("SELECT model, COALESCE(upstream_model, ''), COUNT(*) FROM requests WHERE ts >= ? "
                                    "GROUP BY model, upstream_model", (now - H5,)):
            entry = by_model.setdefault(m, {"model": m, "count": 0, "served": {}})
            entry["count"] += n
            if up:
                entry["served"][up] = entry["served"].get(up, 0) + n
        models = sorted(by_model.values(), key=lambda e: (-e["count"], e["model"]))[:5]
        limit = con.execute(
            "SELECT ts, COALESCE(NULLIF(upstream_model, ''), model), error FROM requests WHERE status = 429 "
            "OR LOWER(COALESCE(error, '')) LIKE '%quota%' OR LOWER(COALESCE(error, '')) LIKE '%limit%' "
            "ORDER BY ts DESC LIMIT 1").fetchone()
        return {"accounts": accts, "last5h": window(H5), "last24h": window(H24), "models5h": models,
                "lastLimitError": {"ts": limit[0], "model": limit[1], "error": _trim(limit[2])} if limit else None}
    finally:
        con.close()


def collect(now: float) -> dict | None:
    """The web_proxy payload, or None when no proxy is installed. Never raises."""
    base = proxy_dir()
    try:
        cfg_path = base / "config.json" if base else None
        if cfg_path is None or not cfg_path.is_file():
            return None
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        cfg = raw if isinstance(raw, dict) else {}
        host = str(cfg.get("host") or "127.0.0.1")
        port = int(cfg.get("port") or 8083)
        db = Path(cfg.get("db_path") or base / "data" / "gemini.db")
    except (OSError, ValueError, TypeError) as e:
        return {"host": None, "port": None, "running": False, "stats": None, "statsError": f"config unreadable ({type(e).__name__})",
                "remainingQuotaPublished": False}
    out = {"host": host, "port": port, "running": _reachable(host, port), "stats": None, "statsError": None,
           "remainingQuotaPublished": False}
    try:
        out["stats"] = _stats(db, now)
    except (sqlite3.Error, OSError, ValueError) as e:
        out["statsError"] = "database not found" if not db.is_file() else f"{type(e).__name__}: {_trim(e)}"
    return out


_GENERIC = {"gemini", "thinking", "high", "low", "medium", "xhigh"}


def served_elsewhere(requested: str, served: dict) -> dict:
    """The served-model counts whose name shares no model word with the requested id (e.g. gemini-4-carbon served as
    "4 Hydrogen"); same-family names such as gemini-4-hydrogen -> "4 Hydrogen" are not a fallback."""
    words = {w for w in requested.lower().replace(".", "-").split("-") if w.isalpha() and w not in _GENERIC}
    return {name: n for name, n in served.items() if not words & set(name.lower().split())}


def lines(data: dict, now: float) -> list[str]:
    """Text rows for `list`, in the same tree style as the account rows."""
    head = f"Web proxy (gemini-web2api, {data['host']}:{data['port']}): " + ("running" if data["running"] else "not running")
    out = [head]
    stats = data["stats"]
    if stats is None:
        return [f"{head} · stats unavailable ({data['statsError']})"]
    rows = []
    for a in stats["accounts"]:
        ok = f"last ok {format_age(a['lastOkAt'], now)}" if a["lastOkAt"] else "never ok"
        # labels repeat (every cookie-file import is "cookie-file"), so the id tells the rows apart
        row = f"account #{a['id']} {a['label']} {a['status']} · u/{a['authuser']} · {ok}"
        if a["failCount"]:
            row += f" · {a['failCount']} fails"
        if a["lastError"] and (a["lastUsedAt"] or 0) > (a["lastOkAt"] or 0):  # older errors were followed by a success
            row += f" · last use failed: {a['lastError']}"
        rows.append(row)
    w5, w24 = stats["last5h"], stats["last24h"]
    rows.append(f"last 5h: {w5['total']} requests ({w5['ok']} ok, {w5['failed']} failed) · "
                f"last 24h: {w24['total']} ({w24['ok']} ok, {w24['failed']} failed)")
    if stats["models5h"]:
        parts = []
        for m in stats["models5h"]:
            other = served_elsewhere(m["model"], m["served"])
            parts.append(f"{m['model']} {m['count']}" +
                         (" (served as " + ", ".join(f"{k} {v}" for k, v in sorted(other.items())) + ")" if other else ""))
        rows.append("by model (5h): " + ", ".join(parts))
    lim = stats["lastLimitError"]
    last = f"{format_age(lim['ts'], now)}, {lim['model']}" + (f", {lim['error']}" if lim["error"] else "") if lim else "none"
    rows.append(f"remaining quota: not published by Google · last limit error: {last}")
    for i, row in enumerate(rows):
        out.append(f"  {dimmed('└' if i == len(rows) - 1 else '├')} {muted(row)}")
    return out
