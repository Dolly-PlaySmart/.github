#!/usr/bin/env python3
"""Google Play releases for the Play Smart Android apps.

Used by the android-builder VM, the android-promote Cloud Run job and the
android-build-and-publish and android-promote-production workflows.
Standard library only. The access token comes from PLAY_ACCESS_TOKEN, or from the
metadata server when PLAY_TOKEN_SOURCE=metadata (a VM or a Cloud Run job running
as the service account). Every change goes through one edit: insert, change,
validate, then commit or delete.

PLAY_CONFIRM_REQUIRED=1 (set on the android-promote job): promote is a dry run
unless --confirm is given, and --confirm needs --go (who gave the go).

The back office starts the android-promote job through the API. It passes
--result-id, and the job writes what happened to gs://$PROMOTE_BUCKET/promote/
(results/<id>.json after a promote, state/<package>.json after a snapshot).
The job's own account is the only writer of these two folders besides the API.

Commands:
  next-version-code  print the highest versionCode Play knows for the app, plus 1
  upload             upload an AAB and release it on the internal track
  promote            copy an internal release to production (staged or 100 %)
  rollout            raise, halt, resume or complete the production rollout
  status             print the internal and production releases
  snapshot           write the internal and production releases (with Google's review state) of
                     several apps to the builds bucket, for the back office
"""

import argparse
import concurrent.futures
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://androidpublisher.googleapis.com/androidpublisher/v3"
UPLOAD_API = "https://androidpublisher.googleapis.com/upload/androidpublisher/v3"
NOTES_MAX = 500
STORAGE_API = "https://storage.googleapis.com/upload/storage/v1/b"
RESULT_ID_RE = re.compile(r"^[a-f0-9-]{8,64}$")
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")


class PlayError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


_tokens = {}
PLAY_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
STORAGE_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"


def token(scope=PLAY_SCOPE):
    if scope in _tokens:
        return _tokens[scope]
    value = os.environ.get("PLAY_ACCESS_TOKEN", "") if scope == PLAY_SCOPE else ""
    if not value and os.environ.get("PLAY_TOKEN_SOURCE") == "metadata":
        req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
            f"?scopes={scope}",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            value = json.loads(resp.read())["access_token"]
    if not value:
        sys.exit("PLAY_ACCESS_TOKEN is not set")
    _tokens[scope] = value
    return value


def request(method, url, body=None, data=None, content_type=None, timeout=120):
    headers = {"Authorization": "Bearer " + token()}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif data is not None:
        payload = data
        headers["Content-Type"] = content_type or "application/octet-stream"
    req = urllib.request.Request(url, data=payload, method=method, headers=headers)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            try:
                message = json.loads(text).get("error", {}).get("message", text)
            except ValueError:
                message = text
            if e.code in (500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt * 5)
                continue
            raise PlayError(e.code, message) from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 3:
                time.sleep(2 ** attempt * 5)
                continue
            raise PlayError(0, str(e)) from None
    raise PlayError(0, "unreachable")


def app(pkg):
    return f"{API}/applications/{urllib.parse.quote(pkg, safe='')}"


class Edit:
    """One Play edit. Deleted on exit unless committed."""

    def __init__(self, pkg):
        self.pkg = pkg
        self.id = None
        self.committed = False

    def __enter__(self):
        self.id = request("POST", f"{app(self.pkg)}/edits", body={})["id"]
        return self

    def __exit__(self, *exc):
        if not self.committed and self.id:
            try:
                request("DELETE", self.url())
            except PlayError:
                pass
        return False

    def url(self, path=""):
        return f"{app(self.pkg)}/edits/{self.id}{path}"

    def track(self, name):
        try:
            return request("GET", self.url(f"/tracks/{name}"))
        except PlayError as e:
            if e.status == 404:
                return {"track": name, "releases": []}
            raise

    def put_track(self, name, releases):
        return request("PUT", self.url(f"/tracks/{name}"), body={"track": name, "releases": releases})

    def validate(self):
        request("POST", self.url(":validate"))

    def commit(self):
        request("POST", self.url(":commit"))
        self.committed = True


def codes(release):
    return [int(c) for c in release.get("versionCodes") or []]


def known_version_codes(edit):
    found = set()
    for b in request("GET", edit.url("/bundles")).get("bundles") or []:
        found.add(int(b["versionCode"]))
    for a in request("GET", edit.url("/apks")).get("apks") or []:
        found.add(int(a["versionCode"]))
    for t in request("GET", edit.url("/tracks")).get("tracks") or []:
        for r in t.get("releases") or []:
            found.update(codes(r))
    return found


def notes(text):
    text = (text or "").strip()
    if not text:
        return []
    return [{"language": "en-US", "text": text[:NOTES_MAX]}]


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    print(text)


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")
    print(f"{name}={value}")


def log_event(**fields):
    """One JSON line on stdout: Cloud Logging stores it as a structured entry."""
    fields.setdefault("severity", "NOTICE")
    print(json.dumps(fields, sort_keys=True), flush=True)


def describe(release):
    fraction = release.get("userFraction")
    rollout = f", {round(float(fraction) * 100, 2)} %" if fraction is not None else ""
    return f"{release.get('name') or '-'} ({', '.join(map(str, codes(release))) or '-'}), {release.get('status')}{rollout}"


# ------------------------------------------------------------------ bucket (back office)

def bucket_name():
    return os.environ.get("PROMOTE_BUCKET", "")


def bucket_put(name, obj):
    """Writes one JSON object under promote/ in the builds bucket (the back office reads it)."""
    bucket = bucket_name()
    if not bucket:
        raise PlayError(0, "PROMOTE_BUCKET is not set")
    url = f"{STORAGE_API}/{bucket}/o?uploadType=media&name={urllib.parse.quote(name, safe='')}"
    payload = json.dumps(obj, sort_keys=True).encode()
    for attempt in range(3):
        req = urllib.request.Request(url, data=payload, method="POST", headers={
            "Authorization": "Bearer " + token(STORAGE_SCOPE), "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30):
                return
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < 2:
                time.sleep(2 ** attempt * 2)
                continue
            raise PlayError(e.code, f"bucket write {name}: {e.read().decode(errors='replace')[:200]}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 2:
                time.sleep(2 ** attempt * 2)
                continue
            raise PlayError(0, f"bucket write {name}: {e}") from None


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_result(result_id, event, message):
    """The outcome of a promote, for the back office. Never fails the job: the log line is the record."""
    if not result_id:
        return
    body = {k: v for k, v in event.items() if k != "severity"}
    body.update(id=result_id, message=message, at=now_iso())
    try:
        bucket_put(f"promote/results/{result_id}.json", body)
    except (PlayError, SystemExit) as e:
        print(f"[result] could not write the result {result_id}: {e}", file=sys.stderr)


def release_view(release, review_state=None):
    return {
        "name": release.get("name") or "",
        "version_codes": codes(release),
        "status": release.get("status") or "",
        "user_fraction": release.get("userFraction"),
        "review_state": review_state,
    }


def review_states(pkg):
    """versionCode -> Google's review state of the production releases (IN_REVIEW, PUBLISHED, ...)."""
    out = {}
    listing = request("GET", f"{app(pkg)}/tracks/production/releases")
    for rel in listing.get("releases") or []:
        state = (rel.get("releaseLifecycleState") or "").replace("RELEASE_LIFECYCLE_STATE_", "")
        for a in rel.get("activeArtifacts") or []:
            if "versionCode" in a and state:
                out[int(a["versionCode"])] = state
    return out


def app_state(pkg):
    """What the back office shows for one app: the latest internal release and the production ones."""
    with Edit(pkg) as edit:
        internal = edit.track("internal").get("releases") or []
        production = edit.track("production").get("releases") or []
    try:
        states, review_error = review_states(pkg), None
    except PlayError as e:
        states, review_error = {}, str(e)
    done = [r for r in internal if r.get("status") == "completed" and codes(r)]
    latest = max(done, key=lambda r: max(codes(r))) if done else None
    live = sorted((r for r in production if codes(r)), key=lambda r: max(codes(r)), reverse=True)[:3]
    return {
        "package": pkg,
        "generated_at": now_iso(),
        "internal": release_view(latest) if latest else None,
        "production": [release_view(r, next((states[c] for c in codes(r) if c in states), None)) for r in live],
        "review_error": review_error,
        "error": None,
    }


def write_state(pkg):
    try:
        state = app_state(pkg)
    except (PlayError, SystemExit) as e:
        state = {"package": pkg, "generated_at": now_iso(), "internal": None, "production": [],
                 "review_error": None, "error": str(e)[:300]}
    bucket_put(f"promote/state/{pkg}.json", state)
    return state


# ------------------------------------------------------------------ commands

def cmd_next_version_code(args):
    with Edit(args.package) as edit:
        found = known_version_codes(edit)
    highest = max(found) if found else 0
    floor = args.at_least or 0
    output("version_code", max(highest + 1, floor))
    output("play_highest_version_code", highest)


# Play refuses an edit when the app changed after the edit was opened (a Console change, another
# commit): "A change was made to the application outside of this Edit, please create a new edit".
# Nothing was committed, so the whole upload is done again in a new edit.
EDIT_ATTEMPTS = 4


def is_stale_edit(e):
    return e.status in (400, 409) and "create a new edit" in str(e).lower()


def with_fresh_edits(package, attempt_fn, attempts=EDIT_ATTEMPTS, pause=30):
    """Runs attempt_fn(attempt) until it returns, opening a new edit after each stale-edit refusal."""
    for attempt in range(1, attempts + 1):
        try:
            return attempt_fn(attempt)
        except PlayError as e:
            if not is_stale_edit(e) or attempt == attempts:
                raise
            wait = pause * attempt
            print(f"{package}: the app changed on Play during this edit ({e}); new edit in {wait} s "
                  f"(attempt {attempt + 1} of {attempts})", flush=True)
            time.sleep(wait)


def cmd_upload(args):
    with open(args.aab, "rb") as f:
        data = f.read()
    release_notes = ""
    if args.notes_file and os.path.exists(args.notes_file):
        with open(args.notes_file, encoding="utf-8") as f:
            release_notes = f.read()
    bundle, uploaded = with_fresh_edits(args.package, lambda attempt: upload_once(args, data, release_notes, attempt))
    summary([
        f"### {args.package}: {args.release_name} on internal testing",
        "",
        f"- versionCode: `{uploaded}`",
        f"- sha256: `{bundle.get('sha256', '')}`",
        f"- Promote with the **Android promote to production** workflow in Dolly-PlaySmart/.github.",
    ])


def upload_once(args, data, release_notes, attempt):
    with Edit(args.package) as edit:
        if args.version_code in known_version_codes(edit):
            if attempt > 1 and args.version_code in codes_on_track(edit, "internal"):
                print(f"versionCode {args.version_code} is already on internal testing (an earlier attempt)")
                return bundle_of(edit, args.version_code), args.version_code
            sys.exit(f"versionCode {args.version_code} already exists on Play for {args.package}")
        print(f"Uploading {args.aab} ({len(data) / 1e6:.1f} MB)")
        bundle = request(
            "POST",
            f"{UPLOAD_API}/applications/{urllib.parse.quote(args.package, safe='')}"
            f"/edits/{edit.id}/bundles?uploadType=media&ackBundleInstallationWarning=true",
            data=data,
            timeout=1800,
        )
        uploaded = int(bundle["versionCode"])
        if uploaded != args.version_code:
            sys.exit(f"The AAB carries versionCode {uploaded}, expected {args.version_code}")
        if args.mapping and os.path.exists(args.mapping):
            with open(args.mapping, "rb") as f:
                request(
                    "POST",
                    f"{UPLOAD_API}/applications/{urllib.parse.quote(args.package, safe='')}"
                    f"/edits/{edit.id}/apks/{uploaded}/deobfuscationFiles/proguard?uploadType=media",
                    data=f.read(),
                    timeout=600,
                )
        release = {
            "name": args.release_name,
            "versionCodes": [str(uploaded)],
            "status": "completed",
        }
        if notes(release_notes):
            release["releaseNotes"] = notes(release_notes)
        edit.put_track("internal", [release])
        edit.validate()
        edit.commit()
    return bundle, uploaded


def codes_on_track(edit, name):
    found = set()
    for r in edit.track(name).get("releases") or []:
        found.update(codes(r))
    return found


def bundle_of(edit, version_code):
    for b in request("GET", edit.url("/bundles")).get("bundles") or []:
        if int(b["versionCode"]) == version_code:
            return b
    return {}


def pick_internal_release(edit, version_code):
    internal = edit.track("internal").get("releases") or []
    if version_code:
        for r in internal:
            if version_code in codes(r):
                return r
        sys.exit(f"versionCode {version_code} is not on the internal track of {edit.pkg}")
    active = [r for r in internal if r.get("status") == "completed" and codes(r)]
    if not active:
        sys.exit(f"No completed release on the internal track of {edit.pkg}")
    return max(active, key=lambda r: max(codes(r)))


def cmd_promote(args):
    event = {
        "event": "android_promote", "package": args.package, "requested_version_code": args.version_code,
        "rollout": args.rollout, "dry_run": True, "go": args.go, "requested_by": args.requested_by,
    }
    try:
        rollout = float(args.rollout)
        if not 0 < rollout <= 100:
            sys.exit("rollout must be in ]0, 100]")
        dry_run = args.dry_run
        if os.environ.get("PLAY_CONFIRM_REQUIRED") == "1":
            dry_run = dry_run or not args.confirm
            if not dry_run and not args.go.strip():
                sys.exit("--confirm needs --go: who gave the go for this release")
        event.update(rollout=rollout, dry_run=dry_run)
        with Edit(args.package) as edit:
            source = pick_internal_release(edit, args.version_code)
            vc = max(codes(source))
            event["version_code"] = vc
            production = edit.track("production").get("releases") or []
            live_releases = [r for r in production if r.get("status") in ("completed", "inProgress", "halted")]
            live = [c for r in live_releases for c in codes(r)]
            current = max(live_releases, key=lambda r: max(codes(r))) if live_releases else None
            event["production_before"] = describe(current) if current else "none"
            if live and vc <= max(live):
                raise SystemExit(f"{args.package}: versionCode {vc} is not above production ({max(live)})")
            release = {"name": source.get("name") or str(vc), "versionCodes": [str(vc)]}
            if rollout >= 100:
                release["status"] = "completed"
            else:
                release["status"] = "inProgress"
                release["userFraction"] = round(rollout / 100.0, 4)
            if args.notes_mode == "copy":
                if source.get("releaseNotes"):
                    release["releaseNotes"] = source["releaseNotes"]
            elif args.notes_mode == "copy-production":
                if current and current.get("releaseNotes"):
                    release["releaseNotes"] = current["releaseNotes"]
            elif args.notes_mode == "custom":
                release["releaseNotes"] = notes(args.notes_text)
            event["release_notes"] = release.get("releaseNotes", [])
            edit.put_track("production", [release])
            edit.validate()
            if dry_run:
                verdict = "validated by Google, not sent (dry run)"
            else:
                edit.commit()
                verdict = "sent to Google review"
        event.update(result="dry_run" if dry_run else "sent_for_review", production_after=describe(release))
    except SystemExit as e:
        event.update(result="refused", reason=str(e.code), severity="WARNING")
        log_event(**event)
        write_result(args.result_id, event, str(e.code))
        raise
    except PlayError as e:
        event.update(result="error", reason=str(e), severity="ERROR")
        log_event(**event)
        write_result(args.result_id, event, str(e))
        raise
    log_event(**event)
    write_result(args.result_id, event, verdict)
    if not dry_run and args.result_id:
        # The page shows the new production release at once. A failure here never undoes the send.
        try:
            write_state(args.package)
        except (PlayError, SystemExit) as e:
            print(f"[state] could not refresh the state of {args.package}: {e}", file=sys.stderr)
    summary([
        f"- **{args.package}**: production {event['production_before']} -> {describe(release)}: {verdict}",
    ])


def cmd_rollout(args):
    with Edit(args.package) as edit:
        releases = edit.track("production").get("releases") or []
        staged = [r for r in releases if r.get("status") in ("inProgress", "halted")]
        if not staged:
            sys.exit(f"{args.package}: no staged production release to change")
        target = max(staged, key=lambda r: max(codes(r)))
        if args.action == "halt":
            target["status"] = "halted"
        elif args.action == "resume":
            target["status"] = "inProgress"
        elif args.action == "complete":
            target["status"] = "completed"
            target.pop("userFraction", None)
        elif args.action == "set":
            rollout = float(args.rollout)
            if not 0 < rollout <= 100:
                sys.exit("rollout must be in ]0, 100]")
            if rollout >= 100:
                target["status"] = "completed"
                target.pop("userFraction", None)
            else:
                current = float(target.get("userFraction") or 0)
                if rollout / 100.0 < current:
                    sys.exit(f"{args.package}: a rollout cannot go down ({current * 100} % now)")
                target["status"] = "inProgress"
                target["userFraction"] = round(rollout / 100.0, 4)
        if target["status"] == "completed":
            # A completed release replaces the one it was rolling out over.
            releases = [target]
        edit.put_track("production", releases)
        edit.validate()
        if args.dry_run:
            verdict = "validated by Google, not sent (dry run)"
        else:
            edit.commit()
            verdict = "done"
    summary([f"- **{args.package}**: {describe(target)}: {verdict}"])


def cmd_status(args):
    with Edit(args.package) as edit:
        lines = [f"- **{args.package}**"]
        for name in ("internal", "production"):
            for r in edit.track(name).get("releases") or []:
                lines.append(f"  - {name}: {describe(r)}")
    summary(lines)


def cmd_snapshot(args):
    packages = [p.strip() for p in args.packages.split(",") if p.strip()]
    if not packages or len(packages) > 60 or not all(PACKAGE_RE.match(p) for p in packages):
        sys.exit("--packages needs 1 to 60 package names")
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        states = list(pool.map(write_state, packages))
    failed = [s["package"] for s in states if s["error"]]
    log_event(event="android_promote_snapshot", apps=len(states), failed=failed,
              requested_by=args.requested_by, severity="WARNING" if failed else "NOTICE")
    summary([f"snapshot: {len(states) - len(failed)} of {len(states)} apps read" + (f", failed: {', '.join(failed)}" if failed else "")])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("next-version-code")
    s.add_argument("--package", required=True)
    s.add_argument("--at-least", type=int, default=0)
    s.set_defaults(func=cmd_next_version_code)

    s = sub.add_parser("upload")
    s.add_argument("--package", required=True)
    s.add_argument("--aab", required=True)
    s.add_argument("--version-code", type=int, required=True)
    s.add_argument("--release-name", required=True)
    s.add_argument("--notes-file")
    s.add_argument("--mapping")
    s.set_defaults(func=cmd_upload)

    s = sub.add_parser("promote")
    s.add_argument("--package", required=True)
    s.add_argument("--version-code", type=int, default=0)
    s.add_argument("--rollout", default="100")
    s.add_argument("--notes-mode", choices=["none", "copy", "copy-production", "custom"], default="none")
    s.add_argument("--notes-text", default="")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--confirm", action="store_true", help="act (needed when PLAY_CONFIRM_REQUIRED=1)")
    s.add_argument("--go", default="", help="who gave the go, logged with the promotion")
    s.add_argument("--requested-by", default="", help="who ran the command, logged with the promotion")
    s.add_argument("--result-id", default="", help="write the outcome to promote/results/<id>.json (back office)")
    s.set_defaults(func=cmd_promote)

    s = sub.add_parser("rollout")
    s.add_argument("--package", required=True)
    s.add_argument("--action", choices=["set", "halt", "resume", "complete"], required=True)
    s.add_argument("--rollout", default="100")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_rollout)

    s = sub.add_parser("status")
    s.add_argument("--package", required=True)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("snapshot")
    s.add_argument("--packages", required=True, help="comma separated package names")
    s.add_argument("--requested-by", default="")
    s.set_defaults(func=cmd_snapshot)

    args = p.parse_args()
    if getattr(args, "result_id", "") and not RESULT_ID_RE.match(args.result_id):
        sys.exit("--result-id must be a lowercase hex id")
    allowed = os.environ.get("PLAY_ALLOWED_COMMANDS")
    if allowed and args.command not in allowed.split(","):
        sys.exit(f"{args.command} is not allowed here (allowed: {allowed})")
    try:
        args.func(args)
    except PlayError as e:
        sys.exit(f"{getattr(args, 'package', '')}: Play API error: {e}")


if __name__ == "__main__":
    main()
