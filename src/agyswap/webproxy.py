"""Optional "Web proxy" section of `list`: local usage counts and health of a gemini-web2api proxy.

Google publishes no remaining quota for the gemini.google.com web app, so this reports only what the proxy itself recorded.
Only host, port and db_path are read from the proxy's config.json (the file also holds secrets), and the accounts.cookie
column is never selected."""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import urllib.request
from pathlib import Path

from agyswap.errors import AgyswapError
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


# ---------- run --via proxy ----------
DEFAULT_MODEL = "gemini-4-neon"  # agy's own default model name does not exist on the proxy
_SUFFIX = re.compile(r"-(xhigh|high|medium|low)$")
_FIX = "start the proxy (its setup script is in the proxy folder), or run without --via proxy"


class ProxyUnavailable(AgyswapError):
    pass


def _base_url() -> tuple[str, str]:
    """(http://host:port, host:port) from the proxy's config.json; raises ProxyUnavailable when no proxy is installed."""
    base = proxy_dir()
    cfg_path = base / "config.json" if base else None
    if cfg_path is None or not cfg_path.is_file():
        raise ProxyUnavailable(f"no web proxy installed (looked for config.json in {base or 'AGYSWAP_WEBPROXY_DIR'}); {_FIX}")
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        cfg = raw if isinstance(raw, dict) else {}
        hostport = f"{cfg.get('host') or '127.0.0.1'}:{int(cfg.get('port') or 8083)}"
    except (OSError, ValueError, TypeError) as e:
        raise ProxyUnavailable(f"the web proxy's config.json is unreadable ({type(e).__name__}); {_FIX}") from e
    return f"http://{hostport}", hostport


def read_api_key() -> str:
    base = proxy_dir()
    try:
        key = (base / "api-key.txt").read_text(encoding="utf-8-sig").strip()
    except (OSError, TypeError, ValueError):
        key = ""
    if not key:
        raise ProxyUnavailable(f"the web proxy's api-key.txt is missing or empty in {base}; run the proxy's setup script to create it")
    return key


def health_check(url: str, key: str) -> None:
    req = urllib.request.Request(f"{url}/v1/models", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read(1)
    except Exception as e:  # URLError, HTTPError, timeouts, OSError; the message never holds the key
        raise ProxyUnavailable(f"the web proxy at {url} did not answer GET /v1/models ({type(e).__name__}: {_trim(e)}); {_FIX}") from e


def _flag_value(args: list[str], flag: str) -> tuple[int, str] | None:
    """(index of the flag, value) for `flag X` or `flag=X`."""
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return i, args[i + 1]
        if a.startswith(flag + "="):
            return i, a.split("=", 1)[1]
    return None


def rewrite_args(agy_args: list[str]) -> tuple[list[str], str]:
    """agy's arguments for the proxy and the model used: modelProvider merged into --settings, the intensity suffix dropped from --model."""
    args = list(agy_args)
    found = _flag_value(args, "--settings")
    if found:
        i, value = found
        try:
            cfg = json.loads(value)
        except ValueError as e:
            raise AgyswapError(f"--settings is not valid JSON, so --via proxy cannot add modelProvider: {e}") from e
        if not isinstance(cfg, dict):
            raise AgyswapError("--settings must be a JSON object for --via proxy to add modelProvider")
        cfg["modelProvider"] = "gemini"
        if args[i].startswith("--settings="):
            args[i] = f"--settings={json.dumps(cfg)}"
        else:
            args[i + 1] = json.dumps(cfg)
    else:
        args += ["--settings", json.dumps({"modelProvider": "gemini"})]
    found = _flag_value(args, "--model")
    if found:
        i, value = found
        model = _SUFFIX.sub("", value)
        if args[i].startswith("--model="):
            args[i] = f"--model={model}"
        else:
            args[i + 1] = model
    else:
        model = DEFAULT_MODEL
        args += ["--model", model]
    return args, model


def prepare_run(agy_args: list[str], env: dict) -> tuple[list[str], dict, str]:
    """Check the proxy answers, then return (agy args, env with the proxy variables, info line). Raises ProxyUnavailable."""
    url, hostport = _base_url()
    key = read_api_key()
    health_check(url, key)
    args, model = rewrite_args(agy_args)
    return (args, {**env, "GEMINI_API_KEY": key, "GOOGLE_GEMINI_BASE_URL": url},
            f"running via the local web proxy ({hostport}, model {model})")
