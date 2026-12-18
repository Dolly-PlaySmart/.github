"""Tests of play_release.py (promote, snapshot and the results the back office reads).
No network: Google Play and the bucket are faked.

    python3 -m unittest discover -s .github/scripts -p 'test_*.py'
"""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import play_release as pr  # noqa: E402

PKG = "gg.dolly.knifeking"
ID = "0a1b2c3d-1111-2222-3333-444455556666"


class FakePlay:
    """Enough of the Play API for one app: tracks in one edit, the lifecycle listing, commit."""

    def __init__(self, internal, production, lifecycle=None, fail_on=None):
        self.tracks = {"internal": internal, "production": production}
        self.lifecycle = lifecycle or []
        self.committed = False
        self.puts = []
        self.fail_on = fail_on

    def __call__(self, method, url, body=None, **_):
        if self.fail_on and self.fail_on in url:
            raise pr.PlayError(403, "The caller does not have permission")
        if method == "POST" and url.endswith("/edits"):
            return {"id": "e1"}
        if method == "GET" and "/edits/e1/tracks/" in url:
            return {"releases": self.tracks[url.rsplit("/", 1)[1]]}
        if method == "PUT" and "/edits/e1/tracks/production" in url:
            self.puts.append(body)
            return body
        if method == "POST" and url.endswith(":validate"):
            return {}
        if method == "POST" and url.endswith(":commit"):
            self.committed = True
            return {}
        if method == "DELETE":
            return {}
        if method == "GET" and url.endswith("/tracks/production/releases"):
            return {"releases": self.lifecycle}
        raise AssertionError(f"unexpected call {method} {url}")


def internal(code, name="1.0.16"):
    return [{"name": f"{name} ({code})", "versionCodes": [str(code)], "status": "completed"}]


def production(code, status="completed", notes=True):
    r = {"name": f"1.0.15 ({code})", "versionCodes": [str(code)], "status": status}
    if notes:
        r["releaseNotes"] = [{"language": "en-US", "text": "Fixes"}]
    return [r]


class Run(unittest.TestCase):
    def setUp(self):
        self.written = {}
        patches = [
            mock.patch.object(pr, "bucket_put", lambda name, obj: self.written.__setitem__(name, obj)),
            mock.patch.dict(os.environ, {"PLAY_CONFIRM_REQUIRED": "1", "PROMOTE_BUCKET": "b"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, play, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(pr, "request", play), mock.patch.object(sys, "argv", ["play_release.py", *argv]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    pr.main()
                    code = 0
                except SystemExit as e:
                    code = e.code if isinstance(e.code, int) else 1
                    err.write(str(e.code))
        return code, out.getvalue(), err.getvalue()

    def promote(self, play, *extra, rollout="100"):
        return self.run_cli(play, "promote", "--package", PKG, "--version-code", "48", "--rollout", rollout,
                            "--notes-mode", "copy-production", "--result-id", ID, *extra)


class PromoteResults(Run):
    def test_without_confirm_is_a_dry_run_and_writes_its_result(self):
        play = FakePlay(internal(48), production(46))
        code, _, _ = self.promote(play, "--requested-by", "kevin@dolly.gg")
        self.assertEqual(code, 0)
        self.assertFalse(play.committed)
        result = self.written[f"promote/results/{ID}.json"]
        self.assertEqual((result["result"], result["dry_run"], result["version_code"]), ("dry_run", True, 48))
        self.assertEqual(result["rollout"], 100.0)
        self.assertEqual(result["id"], ID)
        self.assertEqual(play.puts[0]["releases"][0]["releaseNotes"][0]["text"], "Fixes")
        self.assertNotIn("promote/state/" + PKG + ".json", self.written)

    def test_confirm_commits_writes_the_result_and_refreshes_the_state(self):
        play = FakePlay(internal(48), production(46), lifecycle=[
            {"releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_IN_REVIEW", "activeArtifacts": [{"versionCode": "48"}]}])
        code, out, _ = self.promote(play, "--confirm", "--go", "kevin@dolly.gg in back office, 2026-12-18",
                                    "--requested-by", "kevin@dolly.gg", rollout="20")
        self.assertEqual(code, 0)
        self.assertTrue(play.committed)
        self.assertEqual(play.puts[0]["releases"][0]["status"], "inProgress")
        self.assertEqual(play.puts[0]["releases"][0]["userFraction"], 0.2)
        result = self.written[f"promote/results/{ID}.json"]
        self.assertEqual((result["result"], result["dry_run"]), ("sent_for_review", False))
        self.assertEqual(result["go"], "kevin@dolly.gg in back office, 2026-12-18")
        self.assertIn('"event": "android_promote"', out)
        self.assertIn("promote/state/" + PKG + ".json", self.written)

    def test_a_versionCode_not_above_production_is_refused_and_reported(self):
        play = FakePlay(internal(48), production(48))
        code, _, _ = self.promote(play, "--confirm", "--go", "kevin@dolly.gg in back office, 2026-12-18")
        self.assertNotEqual(code, 0)
        self.assertFalse(play.committed)
        result = self.written[f"promote/results/{ID}.json"]
        self.assertEqual(result["result"], "refused")
        self.assertIn("not above production", result["reason"])

    def test_confirm_without_go_is_refused_and_reported(self):
        play = FakePlay(internal(48), production(46))
        code, _, _ = self.promote(play, "--confirm")
        self.assertNotEqual(code, 0)
        self.assertFalse(play.committed)
        self.assertEqual(self.written[f"promote/results/{ID}.json"]["result"], "refused")

    def test_a_google_error_is_reported(self):
        play = FakePlay(internal(48), production(46), fail_on=":validate")
        code, _, _ = self.promote(play)
        self.assertNotEqual(code, 0)
        result = self.written[f"promote/results/{ID}.json"]
        self.assertEqual(result["result"], "error")
        self.assertIn("permission", result["reason"])

    def test_without_a_result_id_nothing_is_written(self):
        play = FakePlay(internal(48), production(46))
        self.run_cli(play, "promote", "--package", PKG, "--version-code", "48")
        self.assertEqual(self.written, {})

    def test_a_bucket_failure_does_not_fail_the_promotion(self):
        play = FakePlay(internal(48), production(46))
        with mock.patch.object(pr, "bucket_put", side_effect=pr.PlayError(403, "denied")):
            code, _, err = self.promote(play, "--confirm", "--go", "kevin@dolly.gg in back office, 2026-12-18")
        self.assertEqual(code, 0)
        self.assertTrue(play.committed)
        self.assertIn("could not write the result", err)

    def test_a_bad_result_id_is_refused(self):
        play = FakePlay(internal(48), production(46))
        code, _, err = self.run_cli(play, "promote", "--package", PKG, "--result-id", "../x")
        self.assertNotEqual(code, 0)
        self.assertIn("--result-id", err)
        self.assertEqual(self.written, {})


class OptionForm(Run):
    """The API passes every option as --name=value, so a value that starts with "-" is never an option."""

    def test_every_option_accepts_the_equals_form(self):
        play = FakePlay(internal(48), production(46))
        code, _, _ = self.run_cli(
            play, "promote", f"--package={PKG}", "--version-code=48", "--rollout=20", "--notes-mode=none",
            f"--result-id={ID}", "--requested-by=-kevin@dolly.gg", "--go=--confirm in back office, 2026-12-18", "--confirm")
        self.assertEqual(code, 0)
        self.assertTrue(play.committed)
        result = self.written[f"promote/results/{ID}.json"]
        self.assertEqual((result["requested_by"], result["go"], result["rollout"]), ("-kevin@dolly.gg", "--confirm in back office, 2026-12-18", 20.0))
        self.written.clear()
        code, _, _ = self.run_cli(play, "snapshot", f"--packages={PKG},gg.dolly.other", "--requested-by=-x")
        self.assertEqual(code, 0)
        self.assertIn("promote/state/gg.dolly.other.json", self.written)


class Snapshot(Run):
    def test_writes_one_state_file_per_app_with_the_review_state(self):
        play = FakePlay(internal(48), production(46), lifecycle=[
            {"releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_NOT_APPROVED", "activeArtifacts": [{"versionCode": "46"}]}])
        code, _, _ = self.run_cli(play, "snapshot", "--packages", f"{PKG},gg.dolly.other")
        self.assertEqual(code, 0)
        state = self.written[f"promote/state/{PKG}.json"]
        self.assertEqual(state["internal"]["version_codes"], [48])
        self.assertEqual(state["production"][0]["review_state"], "NOT_APPROVED")
        self.assertIsNone(state["error"])
        self.assertIn("promote/state/gg.dolly.other.json", self.written)

    def test_an_app_google_refuses_is_written_with_its_error(self):
        play = FakePlay(internal(48), production(46), fail_on="/edits")
        code, _, _ = self.run_cli(play, "snapshot", "--packages", PKG)
        self.assertEqual(code, 0)
        self.assertIn("permission", self.written[f"promote/state/{PKG}.json"]["error"])

    def test_the_lifecycle_listing_failing_keeps_the_releases(self):
        play = FakePlay(internal(48), production(46), fail_on="/tracks/production/releases")
        self.run_cli(play, "snapshot", "--packages", PKG)
        state = self.written[f"promote/state/{PKG}.json"]
        self.assertEqual(state["production"][0]["version_codes"], [46])
        self.assertIsNone(state["production"][0]["review_state"])
        self.assertIn("permission", state["review_error"])

    def test_package_names_are_checked(self):
        play = FakePlay([], [])
        for bad in ("", "x", "a/b.c", ",".join(f"gg.dolly.a{i}" for i in range(61))):
            code, _, _ = self.run_cli(play, "snapshot", "--packages", bad)
            self.assertNotEqual(code, 0)
        self.assertEqual(self.written, {})

    def test_the_command_is_off_where_not_allowed(self):
        with mock.patch.dict(os.environ, {"PLAY_ALLOWED_COMMANDS": "promote,status"}):
            code, _, err = self.run_cli(FakePlay([], []), "snapshot", "--packages", PKG)
        self.assertNotEqual(code, 0)
        self.assertIn("not allowed", err)


if __name__ == "__main__":
    unittest.main()
