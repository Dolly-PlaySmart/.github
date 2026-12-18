"""Tests of localization_baseline.py. No network: sockets are blocked and HTTP is faked.

    python3 -m unittest discover -s .github/android-builder -p 'test_*.py'
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import localization_baseline as lb  # noqa: E402

APP = "gg.dolly.playsmart.knifeking"
CODE = 42
URL = "https://lookup.example.test/v1/baselines?environment=production&app=stale"
TOKEN = "test-bearer-0123456789"
BUCKET = "gs://example-android-builds"
RUN = "20261218-101010"
REPO = "playsmart-knife-king"
NO_BASELINE = json.dumps({"error": {"code": "NOT_FOUND", "message": "no_baseline"}}).encode()


def baseline(**changes):
    data = {"table": "UI", "app": APP, "version_code": CODE,
            "entries": [{"key": "menu.play", "values": {"en": "Play", "fr": "Jouer"}},
                        {"key": "menu.quit", "values": {"en": "Quit", "fr": "Quitter"}}]}
    data.update(changes)
    return data


def remote(keys, app=APP):
    return json.dumps({"data": {"app": app, "entries": [{"key": k, "values": {}} for k in keys]}}).encode()


class FakeFetch:
    def __init__(self, status=200, body=b"", error=None):
        self.status, self.body, self.error, self.calls = status, body, error, []

    def __call__(self, url, token):
        self.calls.append((url, token))
        if self.error:
            raise self.error
        return self.status, self.body


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body = status, io.BytesIO(body)

    def read(self, n=-1):
        return self._body.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, result):
        self.result, self.requests = result, []

    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class OfflineTestCase(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.create_connection"):
            patcher = mock.patch(target, side_effect=AssertionError("a test reached the network"))
            patcher.start()
            self.addCleanup(patcher.stop)


class ExportTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = os.path.join(tmp.name, "staging")
        self.out = os.path.join(tmp.name, "out")
        os.makedirs(self.stage)
        os.makedirs(self.out)
        self.baseline_out = os.path.join(self.stage, "baseline.json")
        self.log = os.path.join(self.out, "unity-localization-baseline.log")
        self.stdout = os.path.join(self.stage, "stdout.log")
        self.artifact = os.path.join(self.out, lb.ARTIFACT)

    def result_line(self, prefix="BASELINE_RESULT ", **changes):
        result = {"app": APP, "version_code": CODE, "keys": 2, "locales": 2,
                  "path": self.baseline_out}
        result.update(changes)
        return prefix + json.dumps(result)

    def write(self, data=None, raw=None, result=None, lines=None):
        with open(self.baseline_out, "w", encoding="utf-8") as f:
            f.write(raw if raw is not None else json.dumps(data if data is not None else baseline()))
        if lines is None:
            lines = ["Loading project", self.result_line(**(result or {})), "Exiting batchmode"]
        with open(self.log, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def stale(self):
        with open(self.artifact, "w") as f:
            f.write("{not json")

    def run_export(self, exit_code=0, dry_run=True, env=None, fetch=None, logs=None):
        return lb.run(self.baseline_out, logs or [self.log], APP, str(CODE), self.out, exit_code, dry_run,
                      env or {}, fetch)

    def test_valid_export_is_kept_under_the_fixed_name(self):
        self.write()
        self.stale()
        result = self.run_export()
        self.assertEqual(result, {"status": "exported", "keys": 2, "locales": ["en", "fr"], "artifact": lb.ARTIFACT,
                                  "comparison": {"status": "skipped", "reason": "dry_run"}})
        with open(self.artifact, encoding="utf-8") as f:
            self.assertEqual(json.load(f), baseline())
        self.assertFalse(os.path.exists(os.path.join(self.stage, lb.ARTIFACT + ".tmp")))

    def test_locales_from_values_when_not_declared(self):
        data = baseline()
        self.write(data=data)
        self.assertEqual(self.run_export()["locales"], ["en", "fr"])

    def test_prefixed_result_line_is_not_a_success_marker(self):
        self.write(lines=["[Info] " + self.result_line(prefix="BASELINE_RESULT: ")])
        self.assertEqual(self.run_export()["status"], "invalid")

    def test_result_line_from_stdout_when_the_log_has_none(self):
        self.write(lines=["Loading project"])
        with open(self.stdout, "w", encoding="utf-8") as f:
            f.write(self.result_line() + "\n")
        self.assertEqual(self.run_export(logs=[self.log, self.stdout])["status"], "exported")

    def test_invalid_exports_leave_nothing_in_out(self):
        two = baseline()["entries"]
        cases = {
            "table": dict(data=baseline(table="Settings")),
            "app": dict(data=baseline(app="gg.dolly.other")),
            "version bool": dict(data=baseline(version_code=True)),
            "version zero": dict(data=baseline(version_code=0)),
            "version negative": dict(data=baseline(version_code=-42)),
            "version float": dict(data=baseline(version_code=42.0)),
            "version string": dict(data=baseline(version_code="42")),
            "version other": dict(data=baseline(version_code=43)),
            "duplicate key": dict(data=baseline(entries=[two[0], two[0]])),
            "malformed key": dict(data=baseline(entries=[{"key": "menu play", "values": {"en": "x"}}, two[1]])),
            "empty key": dict(data=baseline(entries=[{"key": "", "values": {"en": "x"}}, two[1]])),
            "empty entries": dict(data=baseline(entries=[])),
            "values not object": dict(data=baseline(entries=[{"key": "a", "values": ["x"]}, two[1]])),
            "value not string": dict(data=baseline(entries=[{"key": "a", "values": {"en": 1}}, two[1]])),
            "undeclared locale": dict(data=baseline(entries=[{"key": "a", "values": {"de": "x"}}, two[1]])),
            "duplicate member": dict(raw='{"table": "UI", "table": "UI"}'),
            "nan": dict(raw="NaN"),
            "not json": dict(raw="{"),
            "array": dict(raw="[]"),
            "result key count": dict(result={"keys": 3}),
            "result locales": dict(result={"locales": 1}),
            "result locales list": dict(result={"locales": ["en", "fr"]}),
            "empty translation": dict(data=baseline(entries=[{"key": "a", "values": {"en": " ", "fr": "x"}}, two[1]])),
            "result path": dict(result={"path": os.path.join(self.out, "baseline.json")}),
            "result app": dict(result={"app": "gg.dolly.other"}),
            "result version": dict(result={"version_code": 41}),
            "result not success": dict(result={"status": "failed"}),
            "result success false": dict(result={"success": False}),
            "no result line": dict(lines=["Loading project", "Exiting batchmode"]),
            "two result lines": dict(lines=[self.result_line(), self.result_line()]),
            "result not json": dict(lines=["BASELINE_RESULT {oops"]),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.write(**kwargs)
                self.stale()
                result = self.run_export()
                self.assertEqual(result["status"], "invalid", result)
                self.assertNotIn("keys", result)
                self.assertFalse(os.path.exists(self.artifact))

    def test_missing_baseline_file(self):
        self.write()
        os.remove(self.baseline_out)
        self.assertEqual(self.run_export()["status"], "invalid")

    def test_symlinked_baseline_is_refused(self):
        target = os.path.join(self.stage, "elsewhere.json")
        with open(target, "w") as f:
            json.dump(baseline(), f)
        self.write()
        os.remove(self.baseline_out)
        try:
            os.symlink(target, self.baseline_out)
        except (OSError, NotImplementedError):
            self.skipTest("no symlinks here")
        self.assertEqual(self.run_export()["status"], "invalid")

    def test_unity_failure_or_timeout(self):
        for code, reason in ((1, "Unity exit code 1"), (124, "timeout"), (137, "timeout")):
            with self.subTest(code):
                self.write()
                self.stale()
                self.assertEqual(self.run_export(exit_code=code), {"status": "failed", "reason": reason})
                self.assertFalse(os.path.exists(self.artifact))

    def test_bad_arguments(self):
        self.write()
        result = lb.run(self.baseline_out, [self.log], "not a package", "42", self.out, 0, True, {})
        self.assertEqual(result["status"], "invalid")
        result = lb.run(self.baseline_out, [self.log], APP, "0", self.out, 0, True, {})
        self.assertEqual(result["status"], "invalid")

    def test_dry_run_never_calls_the_lookup(self):
        self.write()
        fetch = FakeFetch(200, remote(["menu.play"]))
        result = self.run_export(dry_run=True, env={lb.URL_ENV: URL, lb.TOKEN_ENV: TOKEN}, fetch=fetch)
        self.assertEqual(result["comparison"]["status"], "skipped")
        self.assertEqual(fetch.calls, [])

    def test_validate_only_retains_export_without_touching_lookup(self):
        self.write()
        fetch = FakeFetch(error=AssertionError("unexpected lookup"))
        env = {lb.URL_ENV: URL, lb.TOKEN_ENV: TOKEN}
        result = lb.run(self.baseline_out, [self.log], APP, str(CODE), self.out, 0,
                        False, env, fetch, validate_only=True)
        self.assertEqual(fetch.calls, [])
        self.assertEqual(result["status"], "exported")
        self.assertEqual(result["comparison"]["status"], "unavailable")
        self.assertTrue(os.path.isfile(self.artifact))

    def test_separate_comparison_failure_keeps_the_retained_artifact(self):
        self.write()
        original = self.run_export()
        env = {lb.URL_ENV: URL, lb.TOKEN_ENV: TOKEN}
        bad = FakeFetch(error=TimeoutError("fixture"))
        result = lb.compare_artifact(json.dumps(original), APP, CODE, self.out, env, bad)
        self.assertEqual(result["status"], "exported")
        self.assertEqual(result["comparison"], {"status": "unavailable", "reason": "network"})
        self.assertTrue(os.path.isfile(self.artifact))
        good = FakeFetch(200, remote(["menu.play"]))
        result = lb.compare_artifact(json.dumps(original), APP, CODE, self.out, env, good)
        self.assertEqual(result["comparison"], {"status": "known", "new_keys": 1, "removed_keys": 0})
        self.assertTrue(os.path.isfile(self.artifact))

    def test_comparison_does_not_expose_url_or_token(self):
        self.write()
        fetch = FakeFetch(200, remote(["menu.play", "menu.gone"]))
        result = self.run_export(dry_run=False, env={lb.URL_ENV: URL, lb.TOKEN_ENV: TOKEN}, fetch=fetch)
        self.assertEqual(result["comparison"], {"status": "known", "new_keys": 1, "removed_keys": 1})
        self.assertEqual(fetch.calls[0][1], TOKEN)
        dumped = json.dumps(result) + lb.describe(result)
        self.assertNotIn(TOKEN, dumped)
        self.assertNotIn("lookup.example.test", dumped)

    def test_main_prints_one_json_line(self):
        self.write()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(lb.URL_ENV, None)
            code = lb.main(["run", "--baseline-out", self.baseline_out, "--log", self.log, "--app", APP,
                            "--version-code", str(CODE), "--out-dir", self.out, "--exit-code", "0",
                            "--dry-run", "false"])
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        result = json.loads(lines[0])
        self.assertEqual(result["comparison"], {"status": "unavailable", "reason": "not_configured"})
        self.assertIn("comparison unavailable", err.getvalue())


class CompareTests(OfflineTestCase):
    KEYS = ["menu.play", "menu.quit"]

    def compare(self, fetch, url=URL, token=TOKEN):
        return lb.compare(self.KEYS, APP, url, token, fetch)

    def test_lookup_url_keeps_the_environment_and_replaces_app(self):
        parts = urllib.parse.urlsplit(lb.lookup_url(URL, APP))
        self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "lookup.example.test", "/v1/baselines"))
        self.assertEqual(urllib.parse.parse_qsl(parts.query), [("environment", "production"), ("app", APP)])
        parts = urllib.parse.urlsplit(lb.lookup_url("https://lookup.example.test/v1/baselines", APP))
        self.assertEqual(urllib.parse.parse_qsl(parts.query), [("app", APP)])

    def test_refused_urls(self):
        for url in ("http://lookup.example.test/v1", "https://user:pw@lookup.example.test/v1", "ftp://x.test/",
                    "not a url", "https:///v1"):
            with self.subTest(url):
                fetch = FakeFetch()
                self.assertEqual(self.compare(fetch, url=url), {"status": "unavailable", "reason": "bad_config"})
                self.assertEqual(fetch.calls, [])

    def test_absent_config_is_unavailable_not_zero(self):
        fetch = FakeFetch()
        self.assertEqual(self.compare(fetch, url=""), {"status": "unavailable", "reason": "not_configured"})
        self.assertEqual(fetch.calls, [])

    def test_bad_token(self):
        fetch = FakeFetch()
        self.assertEqual(self.compare(fetch, token="a\nb")["reason"], "bad_token")
        self.assertEqual(fetch.calls, [])

    def test_known_key_diff(self):
        fetch = FakeFetch(200, remote(["menu.play", "menu.old", "menu.older"]))
        self.assertEqual(self.compare(fetch), {"status": "known", "new_keys": 1, "removed_keys": 2})
        url, token = fetch.calls[0]
        self.assertEqual(token, TOKEN)
        self.assertIn(("app", APP), urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

    def test_known_without_difference(self):
        self.assertEqual(self.compare(FakeFetch(200, remote(self.KEYS)))["new_keys"], 0)

    def test_exact_404_is_the_first_baseline(self):
        self.assertEqual(self.compare(FakeFetch(404, NO_BASELINE)), {"status": "first_baseline"})

    def test_other_404s_are_unavailable(self):
        for body in (json.dumps({"error": {"code": "NOT_FOUND", "message": "no_app"}}).encode(),
                     json.dumps({"error": {"code": "GONE", "message": "no_baseline"}}).encode(),
                     json.dumps({"error": "no_baseline"}).encode(), b"<html>Not Found</html>", b""):
            with self.subTest(body):
                self.assertEqual(self.compare(FakeFetch(404, body)), {"status": "unavailable", "reason": "http_404"})

    def test_errors_are_unavailable(self):
        cases = [(401, NO_BASELINE, "auth"), (403, b"", "auth"), (500, b"", "http_500"), (503, b"{}", "http_503"),
                 (302, b"", "http_302"), (200, b"{}", "malformed"), (200, b"not json", "malformed"),
                 (200, remote(self.KEYS, app="gg.dolly.other"), "malformed"),
                 (200, json.dumps({"data": {"app": APP, "entries": {}}}).encode(), "malformed"),
                 (200, json.dumps({"data": {"app": APP, "entries": [{"values": {}}]}}).encode(), "malformed"),
                 (200, json.dumps({"data": {"app": APP, "entries": [{"key": "a", "values": []}]}}).encode(), "malformed")]
        for status, body, reason in cases:
            with self.subTest(status=status, body=body):
                self.assertEqual(self.compare(FakeFetch(status, body)), {"status": "unavailable", "reason": reason})

    def test_network_error_is_unavailable(self):
        self.assertEqual(self.compare(FakeFetch(error=OSError("down"))), {"status": "unavailable", "reason": "network"})


class HttpGetTests(OfflineTestCase):
    def test_get_with_bearer_and_short_timeout(self):
        opener = FakeOpener(FakeResponse(200, b"{}"))
        self.assertEqual(lb.http_get("https://lookup.example.test/x?app=a", TOKEN, opener), (200, b"{}"))
        req, timeout = opener.requests[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertEqual(timeout, lb.NETWORK_TIMEOUT)

    def test_no_token_no_authorization(self):
        opener = FakeOpener(FakeResponse(200, b"{}"))
        lb.http_get("https://lookup.example.test/x", "", opener)
        self.assertIsNone(opener.requests[0][0].get_header("Authorization"))

    def test_http_error_is_returned(self):
        err = urllib.error.HTTPError("https://lookup.example.test/x", 404, "Not Found", {}, io.BytesIO(NO_BASELINE))
        self.assertEqual(lb.http_get("https://lookup.example.test/x", TOKEN, FakeOpener(err)), (404, NO_BASELINE))

    def test_redirects_are_refused(self):
        self.assertIsNone(lb.NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test/"))


class NoticeTests(unittest.TestCase):
    LINK = ("https://storage.cloud.google.com/example-android-builds/20261218-101010/playsmart-knife-king/"
            "postbuild-localization-baseline.json")

    def diag(self, comparison=None, **changes):
        result = {"status": "exported", "keys": 2, "locales": ["en", "fr"], "artifact": lb.ARTIFACT,
                  "comparison": comparison or {"status": "known", "new_keys": 1, "removed_keys": 0}}
        result.update(changes)
        return json.dumps(result)

    def line(self, diagnostic, status="ok", dry_run=False, copied=True, bucket=BUCKET, run_id=RUN, repo=REPO):
        return lb.notice_line(status, dry_run, diagnostic, copied, bucket, run_id, repo)

    def test_known_with_link(self):
        line = self.line(self.diag())
        self.assertIn("2 keys, 2 locales, 1 new and 0 removed vs the last baseline", line)
        self.assertTrue(line.endswith(f"<{self.LINK}|baseline JSON>"))

    def test_no_link_without_the_bulk_copy(self):
        line = self.line(self.diag(), copied=False)
        self.assertIn("1 new", line)
        self.assertNotIn("https://", line)

    def test_failed_build_dry_run_or_off_keep_the_old_notice(self):
        self.assertEqual(self.line(self.diag(), status="failed"), "")
        self.assertEqual(self.line(self.diag(), dry_run=True), "")
        self.assertEqual(self.line(""), "")
        self.assertEqual(self.line("{oops"), "")

    def test_invalid_export_has_no_count_and_no_link(self):
        line = self.line(json.dumps({"status": "invalid", "reason": "duplicate key"}))
        self.assertTrue(line.startswith(":warning:"))
        self.assertIn("duplicate key", line)
        self.assertNotIn("keys,", line)
        self.assertNotIn("new", line)
        self.assertNotIn("https://", line)

    def test_unavailable_and_first_baseline(self):
        line = self.line(self.diag({"status": "unavailable", "reason": "http_503"}))
        self.assertIn("comparison unavailable (http_503)", line)
        self.assertNotIn(" new ", line)
        self.assertIn("first baseline", self.line(self.diag({"status": "first_baseline"})))

    def test_malformed_known_counts_are_not_shown(self):
        line = self.line(self.diag({"status": "known", "new_keys": "lots", "removed_keys": 0}))
        self.assertIn("comparison unavailable", line)
        self.assertNotIn("lots", line)

    def test_link_rules(self):
        self.assertNotIn("https://", self.line(self.diag(artifact="../other.json")))
        self.assertNotIn("https://", self.line(self.diag(), bucket="https://evil.test"))
        self.assertNotIn("https://", self.line(self.diag(), run_id=".."))
        self.assertNotIn("https://", self.line(self.diag(), repo="a b"))
        self.assertEqual(lb.artifact_url(BUCKET, RUN, REPO, lb.ARTIFACT), self.LINK)


if __name__ == "__main__":
    unittest.main()
