#!/usr/bin/env python3
"""Live progress of an android-builder run, read by the back office (playsmart-api /admin/android-builds).

  status.py stage <state>   record a stage of the app being built ($OUT), then publish
  status.py publish         publish gs://<bucket>/<run id>/status.json

run.sh calls it under a lock (the slots run in parallel) with the run described in AB_* variables.
Per app, $RUN_DIR/<repo>/stages holds one "<state> <UTC time>" line per stage and app.json the
versions known so far; result.json, when present, is the final word. The run log tail is scrubbed of
the same secret values as the logs.
"""
import glob
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

FINAL = {"ok": "done", "failed": "failed", "skipped": "skipped"}
APP_KEYS = ["REPO", "REF", "PACKAGE", "FROM_VERSION", "VERSION_NAME", "VERSION_CODE", "COMMIT", "PUSHED", "MESSAGE"]
SECRETS = ("UNITY_EMAIL", "UNITY_PASSWORD", "UNITY_SERIAL", "AB_KS_PASS", "AB_KA_PASS", "GH_TOKEN", "SLACK_WEBHOOK", "ALMEDIA_KEY")
TOKEN_URL = ("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
             "?scopes=https://www.googleapis.com/auth/devstorage.read_write")


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def env(name: str) -> str:
    return os.environ.get(name, "")


def scrub(text: str) -> str:
    for name in SECRETS:
        value = os.environ.get(name, "")
        if len(value) >= 4:
            text = text.replace(value, "***")
    return text


def read_json(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def stage(state: str) -> None:
    out = env("OUT")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "stages"), "a") as f:
        f.write(f"{state} {now()}\n")
    app = read_json(os.path.join(out, "app.json"))
    app.update({k.lower(): env(k) for k in APP_KEYS if env(k)})
    with open(os.path.join(out, "app.json"), "w") as f:
        json.dump(app, f, indent=2)


def app_status(run_dir: str, entry: str, log_lines: list) -> dict:
    repo = re.split(r"[@=]", entry, maxsplit=1)[0]
    out = os.path.join(run_dir, repo)
    stages = []
    try:
        with open(os.path.join(out, "stages")) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    stages.append({"state": parts[0], "at": parts[1]})
    except OSError:
        pass
    app = read_json(os.path.join(out, "app.json"))
    result = read_json(os.path.join(out, "result.json"))
    state = stages[-1]["state"] if stages else "queued"
    if result.get("status") in FINAL:
        state = FINAL[result["status"]]

    def pick(key: str) -> str:
        return str(result.get(key) or app.get(key) or "")

    seconds = {k: int(result[k]) for k in ("t_sync", "t_prepare", "t_build", "t_upload", "t_total") if str(result.get(k, "")).isdigit()}
    prefix = re.compile(r"^\d\d:\d\d:\d\d " + re.escape(repo) + r"(?=[\s:]|$)")
    return {
        "repo": repo,
        "entry": entry,
        "state": state,
        "ref": pick("ref"),
        "package": pick("package"),
        "from_version": str(app.get("from_version") or ""),
        "version_name": pick("version_name"),
        "version_code": pick("version_code"),
        "commit": pick("commit"),
        "pushed": pick("pushed"),
        "message": str(result.get("message") or ""),
        "sdks": str(result.get("sdks") or ""),
        "config": str(result.get("config") or ""),
        "signature": str(result.get("signature") or ""),
        "symbols": str(result.get("symbols") or ""),
        "seconds": seconds,
        "stages": stages,
        "events": [line for line in log_lines if prefix.match(line)][-20:],
    }


def compose() -> dict:
    run_dir = env("RUN_DIR")
    try:
        with open(os.path.join(run_dir, "entries")) as f:
            entries = [line.strip() for line in f if line.strip()]
    except OSError:
        entries = []
    try:
        with open(env("AB_RUN_LOG"), errors="replace") as f:
            log_lines = [scrub(line.rstrip("\n")) for line in f.readlines()[-400:]]
    except OSError:
        log_lines = []
    apps = [app_status(run_dir, entry, log_lines) for entry in entries]
    return {
        "run_id": env("RUN_ID"),
        "state": "finished" if env("AB_FINISHED_AT") else "running",
        "source": env("AB_SOURCE") or "cli",
        "requested_by": env("AB_REQUESTED_BY"),
        "dry_run": env("DRY_RUN") == "true",
        "workers": int(env("WORKERS") or 1),
        "machine_type": env("AB_MACHINE_TYPE"),
        "tools": env("AB_TOOLS"),
        "started_at": env("AB_STARTED_AT"),
        "updated_at": now(),
        "finished_at": env("AB_FINISHED_AT") or None,
        "apps": apps,
        "log_tail": log_lines[-80:],
    }


def publish() -> None:
    status = compose()
    body = json.dumps(status, indent=1).encode()
    path = os.path.join(env("RUN_DIR"), "status.json")
    with open(path, "wb") as f:
        f.write(body)
    bucket = env("BUCKET").removeprefix("gs://")
    name = f"{env('RUN_ID')}/status.json"
    with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, headers={"Metadata-Flavor": "Google"}), timeout=10) as r:
        token = json.load(r)["access_token"]
    url = (f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media"
           f"&name={urllib.parse.quote(name, safe='')}")
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20):
        pass


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "stage":
        stage(sys.argv[2])
    elif sys.argv[1:] != ["publish"]:
        sys.exit(__doc__)
    try:
        publish()
    except Exception as e:  # the build goes on without live progress
        print(f"status publish failed: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
