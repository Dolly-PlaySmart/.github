#!/usr/bin/env python3
"""Post-build localization baseline of a Play Smart child game (opt-in step of run.sh).

run.sh calls `run` after the AAB passed its checks. It validates the JSON that the extension SDK's
ExportBaselineBatch wrote to a staging file outside the run folder, copies it to a fixed name in the app's
output folder, and (not on a dry run) compares its keys with the last baseline through an optional read-only
lookup. It prints one JSON object (the result.json diagnostic) on stdout, a one-line summary on stderr, and
exits 0 unless it crashes. notify() in run.sh imports notice_line() for the Slack notice.

Never printed or stored: the lookup URL, the bearer token, response bodies.
"""
import argparse
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request

ARTIFACT = "postbuild-localization-baseline.json"
RESULT_TOKEN = "BASELINE_RESULT"
URL_ENV = "LOCALIZATION_BASELINE_URL"
TOKEN_ENV = "LOCALIZATION_BASELINE_TOKEN"
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_LOG_LINE = 1024 * 1024
NETWORK_TIMEOUT = 10

KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
LOCALE_RE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*")
PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:[.][A-Za-z][A-Za-z0-9_]*)+")
VERSION_RE = re.compile(r"[1-9][0-9]{0,9}")
BUCKET_RE = re.compile(r"gs://([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])")
SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")
TOKEN_RE = re.compile(r"[!-~]{1,4096}")


class Invalid(Exception):
    """The export or a response breaks the contract. The message names the rule, never the content."""


def _object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise Invalid("duplicate JSON member")
        obj[key] = value
    return obj


def _constant(_name):
    raise Invalid("non-finite number in JSON")


def parse_json(raw):
    try:
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        return json.loads(text, object_pairs_hook=_object, parse_constant=_constant)
    except (ValueError, RecursionError):
        raise Invalid("not valid JSON") from None


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def read_regular_file(path, limit=MAX_JSON_BYTES):
    try:
        info = os.lstat(path)
    except OSError:
        raise Invalid("no baseline file") from None
    if not stat.S_ISREG(info.st_mode):
        raise Invalid("baseline is not a regular file")
    if info.st_size == 0 or info.st_size > limit:
        raise Invalid("baseline file is empty or too large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as f:
            data = f.read(limit + 1)
    except OSError:
        raise Invalid("baseline file unreadable") from None
    if len(data) > limit:
        raise Invalid("baseline file is empty or too large")
    return data


def validate_baseline(data, app, version):
    """Returns (keys in order, sorted locales) of a valid baseline, else raises Invalid."""
    if not isinstance(data, dict):
        raise Invalid("baseline is not a JSON object")
    if data.get("table") != "UI":
        raise Invalid("table is not UI")
    if data.get("app") != app:
        raise Invalid("app is not the bundle ID of the build")
    found = data.get("version_code")
    if type(found) is not int or found <= 0:
        raise Invalid("version is not a positive integer")
    if found != version:
        raise Invalid("version is not the versionCode of the build")
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise Invalid("entries missing or empty")
    keys, seen, locales = [], set(), None
    for entry in entries:
        if not isinstance(entry, dict):
            raise Invalid("entry is not an object")
        key = entry.get("key")
        if not isinstance(key, str) or not KEY_RE.fullmatch(key):
            raise Invalid("malformed key")
        if key in seen:
            raise Invalid("duplicate key")
        seen.add(key)
        keys.append(key)
        values = entry.get("values")
        if not isinstance(values, dict):
            raise Invalid("entry values is not an object")
        if not values:
            raise Invalid("no locales")
        for locale, text in values.items():
            if not LOCALE_RE.fullmatch(locale):
                raise Invalid("malformed locale")
            if not isinstance(text, str) or not text.strip():
                raise Invalid("missing translation")
        current = set(values)
        if locales is None:
            locales = current
        elif current != locales:
            raise Invalid("inconsistent locales")
    return keys, sorted(locales)


def _result_lines(path):
    found = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith(RESULT_TOKEN + " "):
                    found.append(line[:MAX_LOG_LINE])
    except OSError:
        return None
    return found


def find_result_lines(paths):
    """The BASELINE_RESULT lines of the first given file that has any (the Unity log, then stdout)."""
    readable = False
    for path in paths:
        lines = _result_lines(path)
        if lines is None:
            continue
        readable = True
        if lines:
            return lines
    if not readable:
        raise Invalid("no Unity log")
    return []


def check_result_line(lines, app, version, keys, locales, baseline_out):
    if len(lines) != 1:
        raise Invalid(f"{len(lines)} BASELINE_RESULT lines, expected exactly one")
    obj = parse_json(lines[0][len(RESULT_TOKEN) + 1:].strip())
    if not isinstance(obj, dict) or set(obj) != {"app", "version_code", "keys", "locales", "path"}:
        raise Invalid("BASELINE_RESULT has unexpected fields")
    if obj["app"] != app:
        raise Invalid("BASELINE_RESULT app does not match")
    if type(obj["version_code"]) is not int or obj["version_code"] != version:
        raise Invalid("BASELINE_RESULT version does not match")
    if type(obj["keys"]) is not int or obj["keys"] != len(keys):
        raise Invalid("BASELINE_RESULT key count does not match")
    if type(obj["locales"]) is not int or obj["locales"] != len(locales):
        raise Invalid("BASELINE_RESULT locale count does not match")
    path = obj["path"]
    if not isinstance(path, str) or os.path.normcase(os.path.normpath(path)) != os.path.normcase(os.path.normpath(baseline_out)):
        raise Invalid("BASELINE_RESULT path is not the staging file")


def write_artifact(source, dest):
    """Moves the original validated file into place (same /data mount)."""
    try:
        os.replace(source, dest)
    except OSError:
        raise Invalid("cannot write the artifact") from None


# --- read-only comparison ---------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect, so the bearer is never forwarded anywhere: a 3xx ends as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def lookup_url(base, app):
    """The configured HTTPS URL (environment and other parameters kept) with only `app` appended or replaced."""
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("lookup URL refused")
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "app"]
    query.append(("app", app))
    return urllib.parse.urlunsplit(("https", parts.netloc, parts.path, urllib.parse.urlencode(query), ""))


def _read_limited(resp):
    body = resp.read(MAX_JSON_BYTES + 1)
    if len(body) > MAX_JSON_BYTES:
        raise Invalid("response too large")
    return body


def http_get(url, token, opener=None):
    """(status, body) of a GET; HTTP errors are returned, network errors raised."""
    opener = opener or urllib.request.build_opener(NoRedirect)
    headers = {"Accept": "application/json", "User-Agent": "android-builder"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=NETWORK_TIMEOUT) as resp:
            return resp.status, _read_limited(resp)
    except urllib.error.HTTPError as err:
        try:
            body = _read_limited(err)
        except Invalid:
            raise
        except Exception:
            body = b""
        finally:
            err.close()
        return err.code, body


def _is_no_baseline(body):
    try:
        obj = parse_json(body)
    except Invalid:
        return False
    error = obj.get("error") if isinstance(obj, dict) else None
    return isinstance(error, dict) and error.get("code") == "NOT_FOUND" and error.get("message") == "no_baseline"


def remote_keys(body, app):
    obj = parse_json(body)
    data = obj.get("data") if isinstance(obj, dict) else None
    if not isinstance(data, dict) or data.get("app") != app:
        raise Invalid("unexpected response")
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise Invalid("unexpected response")
    keys = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not entry["key"]:
            raise Invalid("unexpected response")
        if "values" in entry and not isinstance(entry["values"], dict):
            raise Invalid("unexpected response")
        if not KEY_RE.fullmatch(entry["key"]) or entry["key"] in keys:
            raise Invalid("unexpected response")
        keys.add(entry["key"])
    return keys


def _unavailable(reason):
    return {"status": "unavailable", "reason": reason}


def compare(keys, app, url, token, fetch=None):
    """known (key diff), first_baseline (only the exact 404 no_baseline) or unavailable (anything else)."""
    if not url:
        return _unavailable("not_configured")
    try:
        full = lookup_url(url, app)
    except ValueError:
        return _unavailable("bad_config")
    if token and not TOKEN_RE.fullmatch(token):
        return _unavailable("bad_token")
    try:
        status, body = (fetch or http_get)(full, token)
    except Invalid:
        return _unavailable("malformed")
    except Exception:
        return _unavailable("network")
    if status == 404:
        return {"status": "first_baseline"} if _is_no_baseline(body) else _unavailable("http_404")
    if status in (401, 403):
        return _unavailable("auth")
    if status != 200:
        return _unavailable(f"http_{int(status)}")
    try:
        known = remote_keys(body, app)
    except Invalid:
        return _unavailable("malformed")
    new = [k for k in keys if k not in known]
    removed = known - set(keys)
    return {"status": "known", "new_keys": len(new), "removed_keys": len(removed)}


# --- runner entry point -------------------------------------------------------------------------------------

def run(baseline_out, logs, app, version, out_dir, exit_code, dry_run, env=None, fetch=None, validate_only=False):
    env = os.environ if env is None else env
    dest = os.path.join(out_dir, ARTIFACT)
    _remove(dest)
    if not PACKAGE_RE.fullmatch(app or "") or not VERSION_RE.fullmatch(str(version)):
        return {"status": "invalid", "reason": "bad bundle ID or versionCode argument"}
    version = int(version)
    if exit_code in (124, 137):
        return {"status": "failed", "reason": "timeout"}
    if exit_code != 0:
        return {"status": "failed", "reason": f"Unity exit code {exit_code}"}
    try:
        data = parse_json(read_regular_file(baseline_out))
        keys, locales = validate_baseline(data, app, version)
        check_result_line(find_result_lines(logs), app, version, keys, locales, baseline_out)
        write_artifact(baseline_out, dest)
    except Invalid as err:
        _remove(dest)
        return {"status": "invalid", "reason": str(err)}
    result = {"status": "exported", "keys": len(keys), "locales": locales, "artifact": ARTIFACT}
    if dry_run:
        result["comparison"] = {"status": "skipped", "reason": "dry_run"}
    elif validate_only:
        # Keep this result if the separate, optional comparison times out or cannot start.
        result["comparison"] = _unavailable("comparison_not_completed")
    else:
        result["comparison"] = compare(keys, app, env.get(URL_ENV, ""), env.get(TOKEN_ENV, ""), fetch)
    return result


def compare_artifact(diagnostic, app, version, out_dir, env=None, fetch=None):
    """Compare an already validated, retained export; never deletes it. Raises on a malformed diagnostic."""
    env = os.environ if env is None else env
    result = json.loads(diagnostic)
    if not isinstance(result, dict):
        raise ValueError("malformed diagnostic")
    if result.get("status") != "exported":
        return result
    try:
        data = parse_json(read_regular_file(os.path.join(out_dir, ARTIFACT)))
        keys, _ = validate_baseline(data, app, int(version))
    except (Invalid, ValueError):
        return dict(result, comparison=_unavailable("retained artifact unreadable"))
    return dict(result, comparison=compare(keys, app, env.get(URL_ENV, ""), env.get(TOKEN_ENV, ""), fetch))


def _reason_text(result):
    return f"{result.get('status') or 'failed'}: {result.get('reason') or 'unknown'}"[:200]


def describe(result):
    if result.get("status") != "exported":
        return _reason_text(result)
    text = f"{result.get('keys')} keys, {len(result.get('locales') or [])} locales"
    comparison = result.get("comparison") or {}
    status = comparison.get("status")
    if status == "known":
        text += f", {comparison.get('new_keys')} new and {comparison.get('removed_keys')} removed vs the last baseline"
    elif status == "first_baseline":
        text += f", {result.get('keys')} new (first baseline)"
    elif status == "skipped":
        text += ", not compared (dry run)"
    else:
        text += f", comparison unavailable ({comparison.get('reason') or 'unknown'})"
    return text


def artifact_url(bucket, run_id, repo, artifact):
    """Access-controlled console URL of the artifact (never signed, never public), or ""."""
    match = BUCKET_RE.fullmatch(bucket or "")
    if not match or artifact != ARTIFACT:
        return ""
    for segment in (run_id, repo):
        if not isinstance(segment, str) or not SEGMENT_RE.fullmatch(segment):
            return ""
    path = "/".join((match.group(1), run_id, repo, ARTIFACT))
    return "https://storage.cloud.google.com/" + urllib.parse.quote(path, safe="/")


def _slack_escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def notice_line(build_status, dry_run, diagnostic, copied, bucket, run_id, repo):
    """The Slack line: genuine successful builds only; a link only for a valid export whose copy succeeded."""
    if build_status != "ok" or dry_run or not diagnostic:
        return ""
    try:
        result = json.loads(diagnostic)
    except ValueError:
        return ""
    if not isinstance(result, dict):
        return ""
    if result.get("status") != "exported":
        return ":warning: Localization baseline not exported: " + _slack_escape(_reason_text(result))
    keys, locales = result.get("keys"), result.get("locales")
    if type(keys) is not int or keys < 0 or not isinstance(locales, list):
        return ""
    comparison = result.get("comparison")
    comparison = comparison if isinstance(comparison, dict) else {}
    if comparison.get("status") == "known" and not all(
            type(comparison.get(k)) is int and comparison.get(k) >= 0 for k in ("new_keys", "removed_keys")):
        comparison = _unavailable("malformed diagnostic")
    text = ":card_index_dividers: Localization baseline: " + _slack_escape(describe(dict(result, comparison=comparison)))
    link = artifact_url(bucket, run_id, repo, result.get("artifact")) if copied else ""
    if link:
        text += f"   ·   <{link}|baseline JSON>"
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("run", help="validate the staged export, keep it, compare it")
    cmd.add_argument("--baseline-out", required=True, help="the staging file given to -baselineOut")
    cmd.add_argument("--log", action="append", default=[], help="Unity log, then captured stdout")
    cmd.add_argument("--app", required=True)
    cmd.add_argument("--version-code", required=True)
    cmd.add_argument("--out-dir", required=True)
    cmd.add_argument("--exit-code", type=int, required=True)
    cmd.add_argument("--dry-run", choices=("true", "false"), default="false")
    cmd.add_argument("--validate-only", action="store_true", help="retain the export before any optional lookup")
    cmp = sub.add_parser("compare-artifact", help="compare the retained export; diagnostic JSON on stdin")
    cmp.add_argument("--app", required=True)
    cmp.add_argument("--version-code", required=True)
    cmp.add_argument("--out-dir", required=True)
    args = parser.parse_args(argv)
    if args.command == "compare-artifact":
        result = compare_artifact(sys.stdin.read(), args.app, args.version_code, args.out_dir)
    else:
        result = run(args.baseline_out, args.log, args.app, args.version_code, args.out_dir, args.exit_code,
                     args.dry_run == "true", validate_only=args.validate_only)
    print(json.dumps(result, separators=(",", ":")))
    print(describe(result), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
