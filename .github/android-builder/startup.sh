#!/bin/bash
# Startup script of the android-builder VM (instance metadata "startup-script"), run as root at every boot.
# Fetches the builder from Dolly-PlaySmart/.github, runs the requested batch, then powers the VM off.
# Instance metadata: android-run-id, android-apps, android-dry-run, android-tools-ref (default main),
# android-maintenance ("true" keeps the VM up and runs nothing).
set -uo pipefail
export HOME=/root
md() { curl -sf -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"; }

mountpoint -q /data || mount /data || { echo "android-builder: /data is not mounted"; shutdown -h now; exit 1; }
mkdir -p /data/runs

if [ "$(md android-maintenance)" = true ]; then
  echo "android-builder: maintenance mode, nothing runs and the VM stays up"
  exit 0
fi

run_id=$(md android-run-id || true)
if [ -z "$run_id" ] || [ -e "/data/runs/$run_id" ]; then
  echo "android-builder: no pending run, powering off in 10 minutes (shutdown -c to cancel)"
  shutdown -h +10
  exit 0
fi
touch "/data/runs/$run_id"

ref=$(md android-tools-ref || echo main)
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
