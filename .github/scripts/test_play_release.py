"""Tests of play_release.py (promote, snapshot and the results the back office reads).
No network: Google Play and the bucket are faked.

    python3 -m unittest discover -s .github/scripts -p 'test_*.py'
"""
import contextlib
import io
import os
import sys
import unittest
import uuid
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


START = 1_797_588_000  # 2026-12-18T10:00:00Z


class FakeBucket:
    """The builds bucket: generations, create-only writes, Cloud Storage's own creation time."""

    def __init__(self):
        self.now = START
        self.objects = {}
        self.counter = 0

    def put(self, name, obj):
        self.counter += 1
        self.objects[name] = {"obj": obj, "gen": self.counter, "created": self.now}

    def create(self, name, obj):
        if name in self.objects:
            return False
        self.put(name, obj)
        return True

    def replace(self, name, obj, generation):
        if name not in self.objects or str(self.objects[name]["gen"]) != str(generation):
            return False
        self.put(name, obj)
        return True

    def get(self, name):
        o = self.objects.get(name)
        return (o["obj"], str(o["gen"])) if o else None

    def delete(self, name):
        self.objects.pop(name, None)

    def list(self, prefix):
        items = [{"name": n, "created": o["created"]} for n, o in self.objects.items() if n.startswith(prefix)]
        return sorted(items, key=lambda i: i["created"])

    def enqueue(self, **fields):
        rid = fields.pop("id", None) or str(uuid.uuid4())
        self.put(f"promote/queue/{rid}.json", fields)
        return rid

    def result(self, rid):
        return (self.get(f"promote/results/{rid}.json") or (None,))[0]


class QueueTest(Run):
    def setUp(self):
        super().setUp()
        self.bucket = FakeBucket()
        env = mock.patch.dict(os.environ, {"PROMOTE_ALLOWED_EMAILS": "kevin@dolly.gg,Ayrton@dolly.gg"})
        env.start()
        self.addCleanup(env.stop)
        for name, fn in (("bucket_put", self.bucket.put), ("bucket_create", self.bucket.create),
                         ("bucket_replace", self.bucket.replace), ("bucket_get", self.bucket.get),
                         ("bucket_delete", self.bucket.delete), ("bucket_list", self.bucket.list)):
            p = mock.patch.object(pr, name, fn)
            p.start()
            self.addCleanup(p.stop)
        clock = mock.patch.object(pr.time, "time", lambda: self.bucket.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.written = self.bucket.objects  # the parent's helpers read self.written

    def queue(self, play):
        return self.run_cli(play, "queue")

    def validate(self, play, by="kevin@dolly.gg", code=48, rollout=100, notes="copy-production"):
        rid = self.bucket.enqueue(kind="validate", requested_by=by, package=PKG, version_code=code, rollout=rollout, notes=notes)
        self.queue(play)
        return rid

    def send(self, vid, by="kevin@dolly.gg", code=48, rollout=100, notes="copy-production"):
        return self.bucket.enqueue(kind="send", requested_by=by, package=PKG, version_code=code, rollout=rollout, notes=notes, validation_id=vid)


class QueueRules(QueueTest):
    def test_a_validate_is_a_dry_run_that_records_what_it_validated(self):
        play = FakePlay(internal(48), production(46))
        rid = self.validate(play)
        result = self.bucket.result(rid)
        self.assertEqual((result["result"], result["dry_run"], result["notes_mode"], result["rollout"]), ("dry_run", True, "copy-production", 100.0))
        self.assertFalse(play.committed)
        self.assertIn(f"promote/claims/{rid}.json", self.bucket.objects)
        self.assertNotIn(f"promote/locks/{PKG}.json", self.bucket.objects)

    def test_a_validate_never_commits_even_without_the_confirm_switch(self):
        play = FakePlay(internal(48), production(46))
        with mock.patch.dict(os.environ):
            os.environ.pop("PLAY_CONFIRM_REQUIRED")
            self.validate(play)
        self.assertFalse(play.committed)

    def test_a_send_after_a_validation_commits_with_a_go_written_by_the_job(self):
        play = FakePlay(internal(48), production(46))
        vid = self.validate(play, rollout=20)
        self.bucket.now += 120
        sid = self.send(vid, rollout=20)
        self.queue(play)
        self.assertTrue(play.committed)
        result = self.bucket.result(sid)
        self.assertEqual((result["result"], result["go"], result["requested_by"]), ("sent_for_review", "kevin@dolly.gg in back office, 2026-12-18", "kevin@dolly.gg"))
        self.assertIn(f"promote/used/{vid}.json", self.bucket.objects)
        self.assertIn("promote/state/" + PKG + ".json", self.bucket.objects)
        self.assertNotIn(f"promote/locks/{PKG}.json", self.bucket.objects)

    def test_the_go_in_the_request_is_ignored(self):
        play = FakePlay(internal(48), production(46))
        vid = self.validate(play)
        sid = self.bucket.enqueue(kind="send", requested_by="kevin@dolly.gg", package=PKG, version_code=48, rollout=100,
                                  notes="copy-production", validation_id=vid, go="someone else", confirm=True, dry_run=True)
        self.queue(play)
        self.assertEqual(self.bucket.result(sid)["go"], "kevin@dolly.gg in back office, 2026-12-18")

    def test_a_send_without_a_validation_is_refused(self):
        play = FakePlay(internal(48), production(46))
        sid = self.send(str(uuid.uuid4()))
        self.queue(play)
        self.assertFalse(play.committed)
        self.assertEqual(self.bucket.result(sid)["code"], "validation_missing")

    def test_a_send_must_match_the_validation(self):
        play = FakePlay(internal(48), production(46))
        vid = self.validate(play)
        for name, kwargs in (("rollout", {"rollout": 50}), ("code", {"code": 49}), ("notes", {"notes": "none"}), ("person", {"by": "ayrton@dolly.gg"})):
            sid = self.send(vid, **kwargs)
            self.queue(play)
            self.assertEqual(self.bucket.result(sid)["code"], "validation_missing", name)
        self.assertFalse(play.committed)
        self.assertNotIn(f"promote/used/{vid}.json", self.bucket.objects)

    def test_the_result_of_a_send_is_not_a_validation(self):
        play = FakePlay(internal(48), production(46))
        vid = self.validate(play)
        first = self.send(vid)
        self.queue(play)
        again = self.send(first)
        self.queue(play)
        self.assertEqual(self.bucket.result(again)["code"], "validation_missing")
        self.assertEqual(len(play.puts), 2)  # the dry run and the one send

    def test_a_validation_older_than_15_minutes_is_refused(self):
        play = FakePlay(internal(48), production(46))
        vid = self.validate(play)
        self.bucket.now += 16 * 60
        sid = self.send(vid)
        self.queue(play)
        self.assertEqual(self.bucket.result(sid)["code"], "validation_expired")
        self.assertFalse(play.committed)

    def test_a_validation_sends_once(self):
        play = FakePlay(internal(48), production(46))
        vid = self.validate(play)
        self.send(vid)
        self.queue(play)
        second = self.send(vid)
        self.queue(play)
        self.assertEqual(self.bucket.result(second)["code"], "validation_used")
        self.assertEqual(len(play.puts), 2)

    def test_only_the_people_on_the_job_list(self):
        play = FakePlay(internal(48), production(46))
        rid = self.validate(play, by="someone@dolly.gg")
        self.assertEqual(self.bucket.result(rid)["code"], "not_allowed")
        self.assertEqual(play.puts, [])
        with mock.patch.dict(os.environ, {"PROMOTE_ALLOWED_EMAILS": ""}):
            rid = self.validate(play)
        self.assertEqual(self.bucket.result(rid)["code"], "not_allowed")
        rid = self.validate(play, by="AYRTON@dolly.gg")  # the list is not case sensitive
        self.assertEqual(self.bucket.result(rid)["result"], "dry_run")

    def test_bad_requests_never_reach_google(self):
        play = FakePlay(internal(48), production(46))
        good = dict(kind="validate", requested_by="kevin@dolly.gg", package=PKG, version_code=48, rollout=100, notes="none")
        bad = [
            {**good, "kind": "rollout"}, {**good, "kind": "halt"}, {**good, "rollout": 0}, {**good, "rollout": 101},
            {**good, "rollout": "100"}, {**good, "rollout": True}, {**good, "notes": "custom"}, {**good, "package": "../x"},
            {**good, "version_code": 0}, {**good, "version_code": "48"}, {**good, "requested_by": "kevin"},
            {**good, "kind": "send"}, {**good, "kind": "send", "validation_id": "../x"}, {**good, "kind": "snapshot"},
            {"kind": "snapshot", "packages": ["x"]}, {"kind": "snapshot", "packages": []},
        ]
        ids = [self.bucket.enqueue(**fields) for fields in bad]
        self.queue(play)
        for rid, fields in zip(ids, bad):
            self.assertEqual(self.bucket.result(rid)["result"], "refused", fields)
        self.assertEqual(play.puts, [])
        self.assertFalse(play.committed)

    def test_a_request_older_than_5_minutes_is_dropped_untouched(self):
        play = FakePlay(internal(48), production(46))
        rid = self.bucket.enqueue(kind="validate", requested_by="kevin@dolly.gg", package=PKG, version_code=48, rollout=100, notes="none")
        self.bucket.now += 6 * 60
        self.queue(play)
        self.assertIsNone(self.bucket.result(rid))
        self.assertNotIn(f"promote/claims/{rid}.json", self.bucket.objects)

    def test_a_request_is_taken_by_one_execution_only(self):
        play = FakePlay(internal(48), production(46))
        rid = self.bucket.enqueue(kind="validate", requested_by="kevin@dolly.gg", package=PKG, version_code=48, rollout=100, notes="none")
        self.bucket.create(f"promote/claims/{rid}.json", {"at": "x"})  # another execution took it
        self.queue(play)
        self.assertIsNone(self.bucket.result(rid))
        self.assertEqual(play.puts, [])
        self.queue(play)  # a second pass of the same execution does not run it twice either
        done = self.validate(play)
        self.queue(play)
        self.assertEqual(len(play.puts), 1)
        self.assertEqual(self.bucket.result(done)["result"], "dry_run")

    def test_an_empty_queue_ends_at_once(self):
        play = FakePlay(internal(48), production(46))
        code, out, _ = self.queue(play)
        self.assertEqual(code, 0)
        self.assertIn("0 request(s) run", out)


class QueueLocks(QueueTest):
    def lock(self, holder, at):
        self.bucket.put(f"promote/locks/{PKG}.json", {"id": holder, "at": at})

    def test_a_fresh_lock_of_a_running_job_refuses_with_app_busy(self):
        play = FakePlay(internal(48), production(46))
        self.lock(str(uuid.uuid4()), pr.now_iso())
        self.bucket.now += 600  # 10 minutes: the job's timeout, not stale yet
        rid = self.validate(play)
        self.assertEqual(self.bucket.result(rid)["code"], "app_busy")
        self.assertEqual(play.puts, [])

    def test_a_lock_older_than_11_minutes_is_stale(self):
        play = FakePlay(internal(48), production(46))
        self.lock(str(uuid.uuid4()), pr.now_iso())
        self.bucket.now += 11 * 60 + 1
        rid = self.validate(play)
        self.assertEqual(self.bucket.result(rid)["result"], "dry_run")

    def test_a_lock_whose_job_wrote_its_result_is_free(self):
        play = FakePlay(internal(48), production(46))
        holder = str(uuid.uuid4())
        self.bucket.put(f"promote/results/{holder}.json", {"result": "dry_run"})
        self.lock(holder, pr.now_iso())
        rid = self.validate(play)
        self.assertEqual(self.bucket.result(rid)["result"], "dry_run")

    def test_the_lock_is_released_when_google_refuses(self):
        play = FakePlay(internal(48), production(48))
        rid = self.validate(play)
        self.assertEqual(self.bucket.result(rid)["result"], "refused")
        self.assertNotIn(f"promote/locks/{PKG}.json", self.bucket.objects)

    def test_two_apps_do_not_wait_for_each_other(self):
        play = FakePlay(internal(48), production(46))
        self.bucket.put("promote/locks/gg.dolly.other.json", {"id": str(uuid.uuid4()), "at": pr.now_iso()})
        self.assertEqual(self.bucket.result(self.validate(play))["result"], "dry_run")


class QueueSnapshotAndCleanup(QueueTest):
    def test_a_snapshot_needs_no_allow_list_and_writes_the_states(self):
        play = FakePlay(internal(48), production(46))
        self.bucket.enqueue(id="snapshot-1", kind="snapshot", requested_by="anyone@dolly.gg", packages=[PKG, "gg.dolly.other"])
        self.queue(play)
        self.assertIn(f"promote/state/{PKG}.json", self.bucket.objects)
        self.assertIn("promote/state/gg.dolly.other.json", self.bucket.objects)

    def test_old_queue_entries_and_claims_are_deleted_fresh_ones_stay(self):
        play = FakePlay(internal(48), production(46))
        old = self.bucket.enqueue(kind="validate", requested_by="kevin@dolly.gg", package=PKG, version_code=48, rollout=100, notes="none")
        self.bucket.create(f"promote/claims/{old}.json", {"at": "x"})
        self.bucket.now += 25 * 3600
        fresh = self.bucket.enqueue(kind="validate", requested_by="kevin@dolly.gg", package=PKG, version_code=48, rollout=100, notes="none")
        self.queue(play)
        self.assertNotIn(f"promote/queue/{old}.json", self.bucket.objects)
        self.assertNotIn(f"promote/claims/{old}.json", self.bucket.objects)
        self.assertIn(f"promote/queue/{fresh}.json", self.bucket.objects)
        self.assertIn(f"promote/results/{fresh}.json", self.bucket.objects)

    def test_the_queue_command_is_allowed_only_where_listed(self):
        with mock.patch.dict(os.environ, {"PLAY_ALLOWED_COMMANDS": "promote,status"}):
            code, _, err = self.queue(FakePlay([], []))
        self.assertNotEqual(code, 0)
        self.assertIn("not allowed", err)


if __name__ == "__main__":
    unittest.main()
