"""agyswap run --via agy|proxy|auto: argument rewrite, environment, health check and the fallback rules, all offline."""
import json
import os
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

from agyswap import cli, run, usage, webproxy
from agyswap.errors import AgyswapError
from tests.test_run import Base, usage_text

KEY = "SECRET-PROXY-KEY"


class RewriteTest(Base):
    def rewrite(self, *args):
        return webproxy.rewrite_args(list(args))

    def test_model_forms_and_suffixes(self):
        for given, want in (("gemini-4-carbon-high", "gemini-4-carbon"), ("gemini-4-carbon-xhigh", "gemini-4-carbon"),
                            ("gemini-4-carbon-medium", "gemini-4-carbon"), ("gemini-4-carbon-low", "gemini-4-carbon"),
                            ("gemini-4-carbon", "gemini-4-carbon")):
            args, model = self.rewrite("--model", given, "-p", "hi")
            self.assertEqual((model, args[:2]), (want, ["--model", want]))
            args, model = self.rewrite(f"--model={given}")
            self.assertEqual((model, args[0]), (want, f"--model={want}"))

    def test_no_model_uses_the_default_and_settings_are_added(self):
        args, model = self.rewrite("-p", "hi")
        self.assertEqual(model, "gemini-4-neon")
        self.assertEqual(args[:2], ["-p", "hi"])
        self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon")
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"modelProvider": "gemini"})

    def test_existing_settings_are_merged(self):
        args, _ = self.rewrite("--settings", '{"a": 1, "modelProvider": "x"}')
        self.assertEqual(args.count("--settings"), 1)
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"a": 1, "modelProvider": "gemini"})
        args, _ = self.rewrite('--settings={"a": 1}')
        self.assertEqual(json.loads(args[0].split("=", 1)[1]), {"a": 1, "modelProvider": "gemini"})

    def test_invalid_settings_stop(self):
        for bad in ("{nope", "[1]"):
            with self.assertRaises(AgyswapError):
                self.rewrite("--settings", bad)


class ViaBase(Base):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pdir = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {"AGYSWAP_WEBPROXY_DIR": str(self.pdir)})
        env.start()
        self.addCleanup(env.stop)
        self.real_health = webproxy.health_check
        self.health = mock.patch.object(webproxy, "health_check")
        self.health_mock = self.health.start()
        self.addCleanup(self.health.stop)

    def install(self, key=KEY):
        (self.pdir / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": 8083}), encoding="utf-8")
        if key is not None:
            (self.pdir / "api-key.txt").write_text(key + "\n", encoding="utf-8")

    def fetcher(self, default, school):
        texts = {str(self.real_home): default, self.home_of("school"): school}
        return lambda env: usage.classify(texts[env["USERPROFILE"]])


class ViaProxyTest(ViaBase):
    def test_env_args_and_info_line_without_the_key(self):
        self.install()
        self.assertEqual(self.go(None, ["--model", "gemini-4-carbon-high"], via="proxy"), 7)
        argv, env = self.ran()
        self.assertEqual(env["GEMINI_API_KEY"], KEY)
        self.assertEqual(env["GOOGLE_GEMINI_BASE_URL"], "http://127.0.0.1:8083")
        self.assertEqual(env["USERPROFILE"], self.home_of("default"))  # the account's profile folder is kept
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-carbon")
        self.assertIn("running via the local web proxy (127.0.0.1:8083, model gemini-4-carbon)", self.err.getvalue())
        self.assertNotIn(KEY, self.err.getvalue())
        self.assertNotIn(KEY, " ".join(argv))
        self.health_mock.assert_called_once_with("http://127.0.0.1:8083", KEY)

    def test_failures_stop_without_running_agy(self):
        with self.assertRaisesRegex(AgyswapError, "no web proxy installed"):
            self.go(None, via="proxy")
        self.install(key=None)
        with self.assertRaisesRegex(AgyswapError, "api-key.txt"):
            self.go(None, via="proxy")
        self.install(key="  ")
        with self.assertRaisesRegex(AgyswapError, "api-key.txt"):
            self.go(None, via="proxy")
        self.install()
        self.health_mock.side_effect = webproxy.ProxyUnavailable("down; start the proxy")
        with self.assertRaisesRegex(AgyswapError, "down"):
            self.go(None, via="proxy")
        self.assertEqual(self.calls, [])

    def test_cli_exits_non_zero_and_names_the_fix(self):
        self.install()
        self.health_mock.side_effect = webproxy.ProxyUnavailable("down; start the proxy")
        with mock.patch.object(run, "launch", self.launcher), mock.patch.object(run, "WinCred", lambda: self.store):
            self.assertEqual(cli._run_command(["--via", "proxy"]), 1)
        self.assertIn("start the proxy", self.err.getvalue())
        self.assertNotIn(KEY, self.err.getvalue())

    def test_health_check_wraps_urllib_errors_and_hides_the_key(self):
        with mock.patch.object(webproxy, "health_check", self.real_health), mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")) as op:
            with self.assertRaisesRegex(webproxy.ProxyUnavailable, "did not answer") as cm:
                webproxy.health_check("http://127.0.0.1:8083", KEY)
        self.assertNotIn(KEY, str(cm.exception))
        req = op.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:8083/v1/models")
        self.assertEqual(req.get_header("Authorization"), f"Bearer {KEY}")
        self.assertEqual(op.call_args[1]["timeout"], 5)


class ViaAutoTest(ViaBase):
    def test_proxy_only_when_no_account_has_quota(self):
        self.install()
        self.go(None, ["--model", "gemini-4-carbon-high"], via="auto", fetcher=self.fetcher(usage_text(0), usage_text(0)))
        argv, env = self.ran()
        self.assertEqual(env["GOOGLE_GEMINI_BASE_URL"], "http://127.0.0.1:8083")
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-carbon")
        self.assertIn("running via the local web proxy", self.err.getvalue())

    def test_account_with_quota_runs_without_the_proxy(self):
        self.install()
        self.go(None, ["--model", "gemini-4-carbon-high"], via="auto", fetcher=self.fetcher(usage_text(0), usage_text(40)))
        argv, env = self.ran()
        self.assertEqual(env["USERPROFILE"], self.home_of("school"))
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual(argv[1:], ["--model", "gemini-4-carbon-high"])
        self.health_mock.assert_not_called()

    def test_unavailable_proxy_runs_the_start_account_and_warns_once(self):
        self.go(None, ["--model", "m-high"], via="auto", fetcher=self.fetcher(usage_text(0), usage_text(0)))
        argv, env = self.ran()
        self.assertEqual(env["USERPROFILE"], self.home_of("default"))
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual(argv[1:], ["--model", "m-high"])
        self.assertEqual(self.err.getvalue().count("the web proxy is unavailable"), 1)
        self.assertIn("no web proxy installed", self.err.getvalue())

    def test_failed_health_check_also_falls_back(self):
        self.install()
        self.health_mock.side_effect = webproxy.ProxyUnavailable("down")
        self.go(None, via="auto", fetcher=self.fetcher(usage_text(0), usage_text(0)))
        self.assertNotIn("GOOGLE_GEMINI_BASE_URL", self.ran()[1])
        self.assertIn("the web proxy is unavailable", self.err.getvalue())


class ViaAgyUnchangedTest(ViaBase):
    def test_default_and_plain_auto_never_touch_the_proxy(self):
        self.install()
        self.go(None, ["--model", "x-high"])
        self.go(None, ["--model", "x-high"], auto=True, fetcher=self.fetcher(usage_text(0), usage_text(0)))
        for argv, env in self.calls:
            self.assertEqual(argv[1:], ["--model", "x-high"])
            self.assertNotIn("GEMINI_API_KEY", env)
        self.health_mock.assert_not_called()
        self.assertIn("quota left; running Account-1 (default) anyway", self.err.getvalue())

    def test_parser_default_is_agy(self):
        self.assertEqual(cli.build_run_parser().parse_args([]).via, "agy")
