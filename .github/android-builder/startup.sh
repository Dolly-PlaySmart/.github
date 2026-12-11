#!/bin/bash
# Startup script of the android-builder VM (instance metadata "startup-script"), run as root at every boot.
# Picks the pending run, fetches the builder from Dolly-PlaySmart/.github, runs it, then powers the VM off.
# A run comes from one of two places:
#   - the build CLI: instance metadata android-run-id, android-apps, android-dry-run, android-workers,
#     android-requested-by, android-tools-ref (default main);
#   - the back office (playsmart-api POST /admin/android-builds): gs://<bucket>/requests/next.json, run with
#     the tools of main. The request is claimed (deleted) here; one older than 30 minutes is dropped.
# android-maintenance=true keeps the VM up and runs nothing.
# After a change: gcloud compute instances add-metadata android-builder --zone us-central1-a \
#   --metadata-from-file startup-script=.github/android-builder/startup.sh
set -uo pipefail
export HOME=/root
BUCKET=gs://steadfast-karma-433913-r9-android-builds
REQUEST=$BUCKET/requests/next.json
md() { curl -sf -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"; }

mountpoint -q /data || mount /data || { echo "android-builder: /data is not mounted"; shutdown -h now; exit 1; }
mkdir -p /data/runs

if [ "$(md android-maintenance)" = true ]; then
  echo "android-builder: maintenance mode, nothing runs and the VM stays up"
  exit 0
fi

# A back office request: validated, written as /data/runs/<run id>.params for run.sh, then claimed.
claim_request() {
  local gen file=/data/runs/request.json
  gen=$(gcloud storage objects describe "$REQUEST" --format='value(generation)' 2> /dev/null) && [ -n "$gen" ] || return 1
  gcloud storage cat "$REQUEST#$gen" > "$file" 2> /dev/null || return 1
  gcloud storage rm --quiet "$REQUEST#$gen" > /dev/null 2>&1 || { echo "android-builder: could not claim the request"; return 1; }
  run_id=$(python3 - "$file" <<'PY'
import datetime, json, re, sys
r = json.load(open(sys.argv[1]))
entry = re.compile(r"[a-z0-9][a-z0-9-]{0,62}(@(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/-]{0,99})?(=[0-9]{1,4}(\.[0-9]{1,4}){0,3})?")
run_id, apps, by = str(r.get("run_id", "")), r.get("apps"), str(r.get("requested_by", ""))
try:
    age = (datetime.datetime.now(datetime.timezone.utc)
           - datetime.datetime.fromisoformat(str(r.get("requested_at")).replace("Z", "+00:00"))).total_seconds()
except ValueError:
    age = None
problems = [name for name, ok in [
    ("run_id", re.fullmatch(r"\d{8}-\d{6}", run_id)),
    ("apps", isinstance(apps, list) and 0 < len(apps) <= 40 and all(isinstance(a, str) and entry.fullmatch(a) for a in apps)),
    ("dry_run", r.get("dry_run") in (True, False)),
    ("workers", r.get("workers") in (1, 2, 3, 4)),
    ("requested_by", re.fullmatch(r"[A-Za-z0-9._%+@-]{1,120}", by)),
    ("requested_at", age is not None and -300 < age < 1800),
] if not ok]
if problems:
    sys.exit("refused: " + ", ".join(problems))
with open(f"/data/runs/{run_id}.params", "w") as f:
    f.write(f"android-apps={' '.join(apps)}\nandroid-dry-run={'true' if r['dry_run'] else 'false'}\n"
            f"android-workers={r['workers']}\nandroid-requested-by={by}\nandroid-source=back office\n")
print(run_id)
PY
  ) || { echo "android-builder: back office request dropped"; return 1; }
  mv "$file" "/data/runs/$run_id.request.json"
}

run_id=$(md android-run-id || true)
ref=$(md android-tools-ref || echo main)
if [ -z "$run_id" ] || [ -e "/data/runs/$run_id" ]; then
  run_id="" ref=main
  claim_request || run_id=""
fi
if [ -z "$run_id" ] || [ -e "/data/runs/$run_id" ]; then
  echo "android-builder: no pending run, powering off in 10 minutes (shutdown -c to cancel)"
  shutdown -h +10
  exit 0
fi
touch "/data/runs/$run_id"

tools=/data/tools
[ -d "$tools/.git" ] || git clone -q https://github.com/Dolly-PlaySmart/.github.git "$tools"
if git -C "$tools" fetch -q origin "$ref" && git -C "$tools" checkout -qf FETCH_HEAD; then
  echo "android-builder: run $run_id with tools $ref@$(git -C "$tools" rev-parse --short HEAD)"
  bash "$tools/.github/android-builder/run.sh" "$run_id" > "/data/runs/$run_id.log" 2>&1
else
  echo "android-builder: cannot fetch the tools at $ref"
fi
tail -40 "/data/runs/$run_id.log" 2>/dev/null
shutdown -h now
