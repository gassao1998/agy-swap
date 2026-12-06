"""The optional web proxy section of `list`: offline, against a fake proxy folder and a temp SQLite database."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agyswap import commands, webproxy

NOW = 1_800_000_000.0
COOKIE = "SECRET-COOKIE-VALUE"
ADMIN = "SECRET-ADMIN-TOKEN"

SCHEMA = """
CREATE TABLE accounts(id INTEGER PRIMARY KEY, label TEXT, cookie TEXT, status TEXT, note TEXT, created_at INT,
  last_used_at INT, last_ok_at INT, last_error TEXT, fail_count INT, proxy_id INT, authuser INT);
CREATE TABLE requests(id INTEGER PRIMARY KEY, ts INT, model TEXT, upstream_model TEXT, proxy_id INT, proxy_name TEXT,
  account_id INT, account_label TEXT, status INT, error TEXT, ttfb_ms INT, total_ms INT, prompt_chars INT,
  response_chars INT, prompt_tokens INT, output_tokens INT, endpoint TEXT, stream INT);
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class WebProxyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {"AGYSWAP_WEBPROXY_DIR": str(self.dir), "NO_COLOR": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.port = free_port()  # nothing listens on it
        self.db = self.dir / "data" / "gemini.db"

    def write_config(self, **extra):
        cfg = {"host": "127.0.0.1", "port": self.port, "admin_token": ADMIN, **extra}
        (self.dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def make_db(self, requests=(), accounts=((2, "cookie-file", "enabled", 0, NOW - 300, 0, "x" * 200),)):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db)
        con.executescript(SCHEMA)
        for i, label, status, authuser, ok, fails, err in accounts:
            con.execute("INSERT INTO accounts(id, label, cookie, status, authuser, last_ok_at, fail_count, last_error) "
                        "VALUES (?,?,?,?,?,?,?,?)", (i, label, COOKIE, status, authuser, ok, fails, err))
        for ts, model, upstream, status, error in requests:
            con.execute("INSERT INTO requests(ts, model, upstream_model, status, error) VALUES (?,?,?,?,?)",
                        (ts, model, upstream, status, error))
        con.commit()
        con.close()

    def test_absent_install(self):
        self.assertIsNone(webproxy.collect(NOW))  # directory exists, config.json does not
        os.environ["AGYSWAP_WEBPROXY_DIR"] = str(self.dir / "missing")
        self.assertIsNone(webproxy.collect(NOW))

    def test_counts_models_and_limit_error(self):
        self.write_config()
        h = 3600
        self.make_db([
            (NOW - 60, "gemini-4-carbon", "", 200, None),
            (NOW - 120, "alias", "gemini-4-carbon", 200, None),
            (NOW - 180, "gemini-3.8-flash", None, 500, "boom"),
            (NOW - 6 * h, "gemini-3.8-flash", None, 200, None),   # outside 5h, inside 24h
            (NOW - 30 * h, "gemini-3.8-flash", None, 429, "old"),  # outside 24h
            (NOW - 10 * h, "gemini-4-carbon", None, 429, "Quota exceeded for this model"),
        ])
        data = webproxy.collect(NOW)
        self.assertFalse(data["running"])
        stats = data["stats"]
        self.assertEqual(stats["last5h"], {"total": 3, "ok": 2, "failed": 1})
        self.assertEqual(stats["last24h"], {"total": 5, "ok": 3, "failed": 2})
        self.assertEqual(stats["models5h"], [  # grouped by the requested model; upstream_model goes to "served"
            {"model": "alias", "count": 1, "served": {"gemini-4-carbon": 1}},
            {"model": "gemini-3.8-flash", "count": 1, "served": {}},
            {"model": "gemini-4-carbon", "count": 1, "served": {}}])
        self.assertEqual(stats["lastLimitError"]["ts"], NOW - 10 * h)
        self.assertEqual(stats["lastLimitError"]["model"], "gemini-4-carbon")
        acct = stats["accounts"][0]
        self.assertEqual((acct["label"], acct["status"], acct["authuser"], acct["lastOkAt"]), ("cookie-file", "enabled", 0, NOW - 300))
        self.assertLessEqual(len(acct["lastError"]), 80)

    def test_no_limit_error_and_text_output(self):
        self.write_config()
        self.make_db([(NOW - 60, "gemini-4-carbon", None, 200, None)])
        text = "\n".join(webproxy.lines(webproxy.collect(NOW), NOW))
        self.assertIn(f"Web proxy (gemini-web2api, 127.0.0.1:{self.port}): not running", text)
        self.assertIn(f"account #{webproxy.collect(NOW)['stats']['accounts'][0]['id']} cookie-file enabled · u/0 · last ok 5m ago", text)
        self.assertIn("last 5h: 1 requests (1 ok, 0 failed) · last 24h: 1 (1 ok, 0 failed)", text)
        self.assertIn("by model (5h): gemini-4-carbon 1", text)
        self.assertIn("remaining quota: not published by Google · last limit error: none", text)
        self.assertNotIn(COOKIE, text)
        self.assertNotIn(ADMIN, text)

    def test_fallback_to_another_model_is_shown(self):
        self.write_config()
        self.make_db([(NOW - 60, "gemini-4-carbon", "4 Hydrogen", 200, None),
                      (NOW - 70, "gemini-4-carbon", "", 200, None),
                      (NOW - 80, "gemini-4-hydrogen", "4 Hydrogen", 200, None),
                      (NOW - 90, "gemini-4-hydrogen-thinking", "4 Hydrogen High", 200, None)])
        text = "\n".join(webproxy.lines(webproxy.collect(NOW), NOW))
        self.assertIn("gemini-4-carbon 2 (served as 4 Hydrogen 1)", text)
        self.assertIn("gemini-4-hydrogen 1,", text)  # same family: not a fallback
        self.assertNotIn("gemini-4-hydrogen-thinking 1 (served", text)
        self.assertEqual(webproxy.served_elsewhere("gemini-3.1-pro", {"4 Neon": 2}), {"4 Neon": 2})

    def test_account_error_only_when_last_use_failed(self):
        self.write_config()
        self.make_db()
        con = sqlite3.connect(self.db)
        con.execute("UPDATE accounts SET last_error = 'cookie expired', last_used_at = ?", (NOW - 600,))  # older than last ok
        con.commit()
        con.close()
        self.assertNotIn("cookie expired", "\n".join(webproxy.lines(webproxy.collect(NOW), NOW)))
        con = sqlite3.connect(self.db)
        con.execute("UPDATE accounts SET last_used_at = ?", (NOW - 60,))  # newer than last ok: the last use failed
        con.commit()
        con.close()
        self.assertIn("last use failed: cookie expired", "\n".join(webproxy.lines(webproxy.collect(NOW), NOW)))

    def test_running_when_port_open(self):
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            self.write_config(port=srv.getsockname()[1])
            self.make_db()
            self.assertTrue(webproxy.collect(NOW)["running"])

    def test_defaults_when_keys_missing(self):
        (self.dir / "config.json").write_text("{}", encoding="utf-8")
        data = webproxy.collect(NOW)
        self.assertEqual((data["host"], data["port"]), ("127.0.0.1", 8083))
        self.assertIn("stats unavailable (database not found)", "\n".join(webproxy.lines(data, NOW)))

    def test_wrong_schema(self):
        self.write_config()
        self.db.parent.mkdir(parents=True)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE other(x)")
        con.close()
        data = webproxy.collect(NOW)
        self.assertIsNone(data["stats"])
        self.assertIn("no such table", data["statsError"])
        self.assertIn("stats unavailable", webproxy.lines(data, NOW)[0])

    def test_locked_database_does_not_raise(self):
        self.write_config()
        self.make_db()
        with mock.patch("agyswap.webproxy.sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
            data = webproxy.collect(NOW)
        self.assertIn("database is locked", data["statsError"])

    def test_database_is_not_modified_or_created(self):
        self.write_config()
        webproxy.collect(NOW)
        self.assertFalse(self.db.exists())

    def test_broken_config(self):
        (self.dir / "config.json").write_text("{not json", encoding="utf-8")
        data = webproxy.collect(NOW)
        self.assertIn("config unreadable", data["statsError"])

    def test_list_json_and_text(self):
        self.write_config()
        self.make_db([(NOW - 60, "gemini-4-carbon", None, 200, None)])
        stub = mock.Mock(active_number=None, data={"accounts": {}})
        with mock.patch("agyswap.commands.duplicate_warnings", return_value=[]), \
                mock.patch("agyswap.commands.lockstep_warnings", return_value=[]):
            out = commands.list_payload(stub, {}, NOW)
        proxy = out["web_proxy"]
        self.assertEqual(proxy["port"], self.port)
        self.assertIs(proxy["running"], False)
        self.assertIs(proxy["remainingQuotaPublished"], False)
        self.assertEqual(proxy["stats"]["last5h"]["total"], 1)
        self.assertNotIn(COOKIE, json.dumps(out))

    def test_list_payload_omits_key_when_absent(self):
        os.environ["AGYSWAP_WEBPROXY_DIR"] = str(self.dir / "missing")
        stub = mock.Mock(active_number=None, data={"accounts": {}})
        with mock.patch("agyswap.commands.duplicate_warnings", return_value=[]), \
                mock.patch("agyswap.commands.lockstep_warnings", return_value=[]):
            self.assertNotIn("web_proxy", commands.list_payload(stub, {}, NOW))


if __name__ == "__main__":
    unittest.main()
