#!/bin/bash
# Builds Play Smart Android apps on the android-builder VM and releases them on the internal track.
# Started by startup.sh as root, with the run id as argument. The rest comes from
# /data/runs/<run id>.params (a back office request, written by startup.sh) or else instance metadata:
#   android-apps          "all" or space-separated entries <repo>[@<branch>][=<x.y.z>]
#   android-dry-run       "true": build and check only, no upload and no commit
#   android-workers       apps built at the same time (default 1). They share one activated Unity container
#                         per Unity version (one licence activation) and each slot has its own Gradle home.
#   android-requested-by  who asked for the run (an admin email, or the gcloud account of the build CLI)
#   android-source        "back office" or "cli"
#   android-localization-baseline      "true": after the AAB checks, export the child game's localization baseline
#                         with the extension SDK (opt-in, default off; read from instance metadata only)
#   android-localization-baseline-url  optional read-only lookup (HTTPS, environment included) the export is
#                         compared with; its bearer is the secret android-builder-localization-baseline-token
# Everything the run produces goes to gs://steadfast-karma-433913-r9-android-builds/<run id>/; status.json
# there is rewritten at every stage and every minute (status.py), the back office reads it.
set -uo pipefail
export HOME=/root

RUN_ID=$1
PROJECT=steadfast-karma-433913-r9
BUCKET=gs://$PROJECT-android-builds
ORG=Dolly-PlaySmart
PLAY_SCOPE=https://www.googleapis.com/auth/androidpublisher
JDK=/opt/unity/Editor/Data/PlaybackEngines/AndroidPlayer/OpenJDK
KEYTOOL=$JDK/bin/keytool
BUNDLETOOL="/opt/unity/Editor/Data/PlaybackEngines/AndroidPlayer/Tools/bundletool-all-*.jar"
FIREBASE=/data/firebase/firebase
TOOLS=$(cd "$(dirname "$0")/.." && pwd)
RUN_DIR=/data/out/$RUN_ID
UNITY_TIMEOUT=120m
DEADLINE=$(( $(date +%s) + 7 * 3600 ))   # no app starts after 7 h; the VM itself hard-stops at 8 h
APP_MIN_TIME=$(( 75 * 60 ))
# Opt-in post-build localization baseline (localization_baseline.py). The staging folder is on /data but outside
# RUN_DIR, so nothing unvalidated is ever copied to the bucket.
LOC_METHOD=PlaySmart.Extension.Editor.Localization.PlaySmartRemoteCopyRelease.ExportBaselineBatch
LOC_HOST_REPO=playsmart-app
LOC_STAGING=/data/localization-staging
LOC_ARTIFACT=postbuild-localization-baseline.json   # same name as localization_baseline.ARTIFACT
LOC_TIMEOUT=10m
LOC_ENABLED=false LOC_URL="" LOC_TOKEN="" LOC_BASELINE=""
mkdir -p "$RUN_DIR" /data/repos /data/gradle /data/unity-cache

log() { echo "$(date -u +%H:%M:%S) $*"; }
md() { curl -sf -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"; }
PARAMS=/data/runs/$RUN_ID.params
param() { if [ -f "$PARAMS" ]; then sed -n "s/^$1=//p" "$PARAMS" | head -1; else md "$1"; fi; }
token() {
  curl -sf -H 'Metadata-Flavor: Google' \
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token?scopes=$1" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])'
}
secret() { gcloud secrets versions access latest --secret "android-builder-$1" --project "$PROJECT" 2>/dev/null; }
git_auth() { git -c credential.helper= -c 'credential.helper=!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f' "$@"; }

# Replaces every secret value found in the given files with ***.
scrub() {
  python3 - "$@" <<'PY'
import os, sys
values = [os.environ[k].encode() for k in ("UNITY_EMAIL", "UNITY_PASSWORD", "UNITY_SERIAL", "AB_KS_PASS", "AB_KA_PASS", "GH_TOKEN", "SLACK_WEBHOOK", "ALMEDIA_KEY")
          if len(os.environ.get(k, "")) >= 4]
for path in sys.argv[1:]:
    if not os.path.isfile(path):
        continue
    with open(path, "rb") as f:
        data = f.read()
    clean = data
    for v in values:
        clean = clean.replace(v, b"***")
    if clean != data:
        with open(path, "wb") as f:
            f.write(clean)
PY
}

load_secrets() {
  local name var missing=""
  for name in unity-email:UNITY_EMAIL unity-password:UNITY_PASSWORD unity-serial:UNITY_SERIAL \
              keystore-pass:AB_KS_PASS github-token:GH_TOKEN; do
    var=${name#*:}
    printf -v "$var" '%s' "$(secret "${name%%:*}")"
    [ -n "${!var}" ] || missing+=" android-builder-${name%%:*}"
    export "${var?}"
  done
  # The upload keystore is PKCS12: the keystore password also opens the key, so there is no alias password.
  AB_KA_PASS=$AB_KS_PASS
  SLACK_WEBHOOK=$(secret slack-webhook)
  export AB_KA_PASS SLACK_WEBHOOK
  [ -n "$SLACK_WEBHOOK" ] || log "No android-builder-slack-webhook: no notice in #playsmart-builds"
  [ -z "$missing" ] || { log "Missing in Secret Manager:$missing"; return 1; }
}

# One container per Unity version, activated once per run (under a lock: workers share it) and
# returned at the end.
CONTAINER=""
unity_container() {
  CONTAINER="unity-${1//./-}"
  (
    flock 9
    docker exec "$CONTAINER" test -f /root/.ab-activated > /dev/null 2>&1 && exit 0
    activate_unity "$1" "$CONTAINER"
  ) 9> "/data/runs/$CONTAINER.lock"
}

activate_unity() { # version, container name
  local version=$1 name=$2 t
  t=$(date +%s)
  docker rm -f "$name" >/dev/null 2>&1
  # Docker's default soft limit of 1024 open files is too low: after ~20 builds a Unity process passed it and
  # aborted (Requested file descriptor exceeds maximum, run 20261211-182435).
  docker run -d --name "$name" --ulimit nofile=65536:65536 \
    -v /data:/data -v /data/gradle:/root/.gradle -v /data/unity-cache:/root/.cache/unity3d \
    --entrypoint sleep "unityci/editor:ubuntu-$version-android-3" infinity >/dev/null || return 1
  docker exec "$name" git config --global credential.helper '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
  # The extension SDK's Prepare Release regenerates the CJK fonts with a Python script that needs fontTools,
  # which the GameCI image lacks. Ubuntu's own package, not pip.
  docker exec -e DEBIAN_FRONTEND=noninteractive "$name" bash -c \
    'apt-get update -qq && apt-get install -y -qq --no-install-recommends python3-fonttools && python3 -c "import fontTools"' \
    > "$RUN_DIR/fonttools-$version.log" 2>&1 || { log "Unity $version: fontTools install failed, see fonttools-$version.log"; docker rm -f "$name" >/dev/null; return 1; }
  if ! docker exec -e UNITY_EMAIL -e UNITY_PASSWORD -e UNITY_SERIAL "$name" bash -c \
      'unity-editor -quit -nographics -serial "$UNITY_SERIAL" -username "$UNITY_EMAIL" -password "$UNITY_PASSWORD" -logFile /tmp/activation.log > /dev/null 2>&1'; then
    docker cp "$name:/tmp/activation.log" "$RUN_DIR/activation-$version.log" >/dev/null 2>&1
    scrub "$RUN_DIR/activation-$version.log"
    docker rm -f "$name" >/dev/null
    log "Unity $version activation failed, see activation-$version.log"
    return 1
  fi
  docker exec "$name" rm -f /tmp/activation.log
  docker exec "$name" touch /root/.ab-activated
  log "Unity $version activated in $(( $(date +%s) - t )) s"
}

# Returns the licence of every Unity container (also the ones a crashed run left) and removes them.
return_licenses() {
  local name
  for name in $(docker ps -a --format '{{.Names}}' | grep '^unity-'); do
    if ! docker exec "$name" test -f /root/.ab-activated > /dev/null 2>&1; then
      :
    elif docker exec -e UNITY_EMAIL -e UNITY_PASSWORD "$name" bash -c \
        'unity-editor -quit -nographics -returnlicense -username "$UNITY_EMAIL" -password "$UNITY_PASSWORD" -logFile /dev/null > /dev/null 2>&1'; then
      log "${name#unity-} license returned"
    else
      log "${name#unity-} license return FAILED: free the seat at id.unity.com"
    fi
    docker rm -f "$name" >/dev/null
  done
}

unity() { # project dir, method, log file, extra env names
  local dir=$1 method=$2 logfile=$3 name code
  shift 3
  local envs=(-e "AB_OUT=$OUT" -e GH_TOKEN)
  # Slot 1 keeps the historical Gradle home; other slots get their own, so one build stopping its
  # Gradle daemon never kills another build's.
  [ "${SLOT:-1}" = 1 ] || envs+=(-e "GRADLE_USER_HOME=/root/.gradle/slot$SLOT")
  # Same for the Package Manager cache: two slots downloading one package into the shared cache
  # collide (ENOENT under /root/.cache/Unity/upm, run 20261211-164843).
  [ "${SLOT:-1}" = 1 ] || envs+=(-e "UPM_CACHE_ROOT=/root/.cache/Unity/upm-slot$SLOT")
  for name in "$@"; do envs+=(-e "$name"); done
  docker exec "${envs[@]}" "$CONTAINER" timeout --kill-after=2m "$UNITY_TIMEOUT" \
    unity-editor -quit -nographics -projectPath "$dir" -buildTarget Android \
    -executeMethod "AndroidBuilderBatch.$method" -logFile "$logfile" > /dev/null 2>&1
  code=$?
  if [ "$code" = 124 ] || [ "$code" = 137 ]; then
    log "Unity $method timed out after $UNITY_TIMEOUT"
    docker exec "$CONTAINER" pkill -9 -f -- "-projectPath $dir " > /dev/null 2>&1
  fi
  scrub "$logfile"
  return "$code"
}

write_result() { # status, message
  local copied=false
  STATUS=$1 MESSAGE=$2 python3 - "$OUT/result.json" <<'PY'
import json, os, sys
keys = ["REPO", "REF", "PACKAGE", "VERSION_NAME", "VERSION_CODE", "COMMIT", "PUSHED", "STATUS", "MESSAGE",
        "SDKS", "CONFIG", "SIGNATURE", "SYMBOLS", "T_SYNC", "T_PREPARE", "T_BUILD", "T_UPLOAD", "T_TOTAL"]
result = {k.lower(): os.environ.get(k, "") for k in keys}
# Opt-in post-build localization baseline (localization_baseline.py): only on a successful build.
if os.environ.get("STATUS") == "ok" and os.environ.get("LOC_BASELINE"):
    try:
        result["localization_baseline"] = json.loads(os.environ["LOC_BASELINE"])
    except ValueError:
        pass
with open(sys.argv[1], "w") as f:
    json.dump(result, f, indent=2)
PY
  case $1 in ok) stage "done" ;; *) stage "$1" ;; esac
  # The app's logs, so the back office can show them before the run ends (the AAB follows at the end).
  find "$OUT" -maxdepth 1 -type f \( -name '*.log' -o -name '*.txt' -o -name '*.json' \) |
    gcloud storage cp --quiet -I "$BUCKET/$RUN_ID/$REPO/" > /dev/null 2>&1 && copied=true || log "$REPO logs not copied to $BUCKET"
  AB_COPIED=$copied notify "$1" "$2"
}

# Live progress (status.py): one stage line per app, then status.json in the bucket. One writer at a time.
stage() { flock "$RUN_DIR/.status.lock" python3 "$TOOLS/android-builder/status.py" stage "$1"; }
publish_status() { flock "$RUN_DIR/.status.lock" python3 "$TOOLS/android-builder/status.py" publish; }

# Build notice in #playsmart-builds, in the format of the other build tool. Optional: needs the
# android-builder-slack-webhook secret (an incoming webhook of that channel). Never on a dry run.
notify() { # status, message
  [ -n "${SLACK_WEBHOOK:-}" ] && [ "$DRY_RUN" != true ] && [ "$1" != skipped ] || return 0
  STATUS=$1 MESSAGE=$2 python3 - "$TOOLS/android-apps.json" <<'PY' || log "Slack notice failed"
import json, os, sys, urllib.request
e = os.environ.get
name = next((a["name"] for a in json.load(open(sys.argv[1]))["apps"] if a["repo"] == e("REPO")), e("REPO"))
secs = int(e("T_TOTAL") or 0)
details = (f"Android · AAB   ·   v{e('VERSION_NAME') or '?'} ({e('VERSION_CODE') or '?'})   ·   ⎇ {e('REF') or '?'}"
           f"   ·   {e('PACKAGE') or e('REPO')}   ·   :stopwatch: {secs // 60}m {secs % 60}s")
config = "   ·   ".join(x for x in [e("CONFIG"), f"upload key {e('SIGNATURE')}" if e("SIGNATURE") else "",
                                   e("SDKS"), f"symbols: {e('SYMBOLS')}" if e("SYMBOLS") else ""] if x)
if e("STATUS") == "ok":
    text = f":white_check_mark: *{name}* — uploaded to Google Play (internal track)\n{details}"
else:
    text = f":x: *{name}* — build failed\n{details}"
if config:
    text += f"\n{config}"
# Opt-in post-build localization baseline: successful builds only; the link only when this copy succeeded.
if e("STATUS") == "ok" and e("LOC_BASELINE"):
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "android-builder"))
        import localization_baseline
        line = localization_baseline.notice_line(e("STATUS"), e("DRY_RUN") == "true", e("LOC_BASELINE"),
                                                 e("AB_COPIED") == "true", e("BUCKET"), e("RUN_ID"), e("REPO"))
        if line:
            text += f"\n{line}"
    except Exception:
        pass
if e("STATUS") != "ok":
    text += f"\n```{e('MESSAGE')}```"
req = urllib.request.Request(os.environ["SLACK_WEBHOOK"], data=json.dumps({"text": text}).encode(),
                             headers={"Content-Type": "application/json"})
urllib.request.urlopen(req, timeout=20).read()
PY
}

# The first builder or compiler error of a Unity log, cut to 300 characters.
unity_error() {
  local line
  line=$(grep -m1 -oE '\[AndroidBuilder\] FAIL.*|error CS[0-9]+:.*|BuildFailedException.*|Exception: .*|[A-Za-z0-9.@-]+: ENOENT.*|Assertion .* failed' "$1" 2> /dev/null | head -1)
  [ -n "$line" ] || ! unity_crashed "$1" || line="Unity crashed"
  echo "${line:0:300}"
}

# A crash of the editor or of a helper the builds share (licensing client, Package Manager cache), not a
# project error: worth one more try.
unity_crashed() { grep -qE 'Obtained [0-9]+ stack frames|Assertion .* failed|: ENOENT' "$1" 2> /dev/null; }
prepared() { grep -q '\[AndroidBuilder\] PREPARE OK' "$OUT/unity-prepare.log"; }
built() { [ -f "$OUT/$PACKAGE.aab" ]; }

# unity, then once more if Unity crashed without producing what the stage checks for.
unity_retry() { # project dir, method, log file, success check function, extra env names
  local dir=$1 method=$2 logfile=$3 ok=$4
  shift 4
  unity "$dir" "$method" "$logfile" "$@"
  "$ok" && return 0
  unity_crashed "$logfile" || return 1
  log "$REPO: Unity crashed during $method ($(unity_error "$logfile")), one more try"
  mv "$logfile" "${logfile%.log}-crash.log"
  unity "$dir" "$method" "$logfile" "$@"
}

free_gb() { df -BG --output=avail /data | tail -1 | tr -dc 0-9; }

# Moves the Play Smart SDK and extension SDK to their latest release tag in Packages/manifest.json.
bump_sdks() { # project dir
  local manifest=$1/Packages/manifest.json pair pkg repo current latest
  SDKS=""
  for pair in gg.dolly.playsmart.sdk:playsmart-sdk gg.dolly.playsmart.extension.sdk:playsmart-extension-sdk; do
    pkg=${pair%%:*} repo=${pair#*:}
    current=$(grep -o "\"$pkg\": *\"https://github.com/$ORG/$repo.git#v[0-9.]*\"" "$manifest" | sed 's/.*#v//; s/"$//')
    [ -n "$current" ] || { SDKS+="${SDKS:+, }$repo not pinned to a tag"; continue; }
    latest=$(git_auth ls-remote --tags --refs "https://github.com/$ORG/$repo.git" |
      sed -n 's#.*refs/tags/v\([0-9]*\.[0-9]*\.[0-9]*\)$#\1#p' | sort -V | tail -1)
    [ -n "$latest" ] || { log "cannot list the $repo tags"; return 1; }
    latest=$(printf '%s\n%s\n' "$current" "$latest" | sort -V | tail -1)
    if [ "$latest" != "$current" ]; then
      perl -pi -e "s{(\"\Q$pkg\E\": *\"https://github.com/\Q$ORG/$repo\E\.git#v)[0-9.]+\"}{\${1}$latest\"}" "$manifest"
      SDKS+="${SDKS:+, }$repo $current -> $latest"
    else
      SDKS+="${SDKS:+, }$repo $current"
    fi
  done
}

# The Almedia (Freecash) Android key is never committed: it comes from Secret Manager at build time.
set_almedia_key() { # project dir
  local asset=$1/Assets/Almedia/Resources/AlmediaSettings.asset
  [ -f "$asset" ] && grep -qE $'^  _androidIntegrationKey: *\r?$' "$asset" || return 0
  ALMEDIA_KEY=$(secret "almedia-key-$REPO"); export ALMEDIA_KEY
  [[ $ALMEDIA_KEY =~ ^[A-Za-z0-9]{16,64}$ ]] || { log "android-builder-almedia-key-$REPO is missing or malformed"; return 1; }
  perl -pi -e 's/^(  _androidIntegrationKey:)[^\r\n]*/$1 $ENV{ALMEDIA_KEY}/' "$asset"
  log "$REPO Almedia Android key set from Secret Manager"
}

# Signs a throwaway jar with the upload key before Unity runs, so a wrong password fails in seconds.
check_upload_key() { # keystore, alias
  docker exec -e AB_KS_PASS "$CONTAINER" bash -c 'd=$(mktemp -d) && cd "$d" && echo x > a.txt && "$2/bin/jar" cf t.jar a.txt &&
    "$2/bin/jarsigner" -keystore "$0" -storepass:env AB_KS_PASS -keypass:env AB_KS_PASS t.jar "$1" > /dev/null 2>&1
    r=$?; rm -rf "$d"; exit $r' "$1" "$2" "$JDK"
}

# Native symbols to Crashlytics, with two retries on a network or server error. Never fails the build:
# the .symbols.zip stays in the run folder in the bucket.
upload_symbols() { # project dir
  local zip app_id wait dir
  zip=$(ls "$OUT"/*.symbols.zip 2> /dev/null | head -1)
  [ -n "$zip" ] || { SYMBOLS="none produced"; return 0; }
  app_id=$(python3 -c 'import json, sys; print(next(c["client_info"]["mobilesdk_app_id"] for c in json.load(open(sys.argv[1]))["client"]
    if c["client_info"]["android_client_info"]["package_name"] == sys.argv[2]))' "$1/Assets/google-services.json" "$PACKAGE" 2> /dev/null)
  [ -n "$app_id" ] || { SYMBOLS="kept, no Firebase app for $PACKAGE"; return 0; }
  mkdir -p "$(dirname "$FIREBASE")"
  (
    flock 9
    [ -x "$FIREBASE" ] || { curl -sfL -o "$FIREBASE.tmp" https://firebase.tools/bin/linux/latest &&
      chmod +x "$FIREBASE.tmp" && mv "$FIREBASE.tmp" "$FIREBASE"; }
  ) 9> "$FIREBASE.lock"
  [ -x "$FIREBASE" ] || { SYMBOLS="kept, firebase CLI unavailable"; return 0; }
  # The CLI wants a folder of .so files (Unity zips them as .so.sym) and calls `java` from PATH, which the
  # Unity image lacks: without both it fails with "java command failed".
  dir="$OUT/symbols"
  rm -rf "$dir" && python3 -m zipfile -e "$zip" "$dir" ||
    { rm -rf "$dir"; SYMBOLS="kept, $(basename "$zip") could not be unzipped"; return 0; }
  find "$dir" -name '*.so.sym' -exec sh -c 'for f; do mv "$f" "${f%.sym}"; done' _ {} +
  SYMBOLS="kept, Crashlytics upload failed (symbols.log)"
  for wait in 0 20 60; do
    sleep "$wait"
    if docker exec -e "JAVA_HOME=$JDK" "$CONTAINER" bash -c 'PATH="$JAVA_HOME/bin:$PATH" exec "$@"' _ \
        "$FIREBASE" crashlytics:symbols:upload --non-interactive --app="$app_id" "$dir" > "$OUT/symbols.log" 2>&1; then
      SYMBOLS="uploaded to Crashlytics"; break
    fi
    grep -qiE '(^|[^0-9])5[0-9]{2}([^0-9]|$)|ECONNRESET|ETIMEDOUT|socket hang up|timed out|unavailable' "$OUT/symbols.log" || break
  done
  rm -rf "$dir"
}

# Opt-in post-build localization baseline of a child game (instance metadata android-localization-baseline=true).
# The extension SDK exports the baseline of the built project into a staging folder outside the run folder;
# localization_baseline.py validates it, keeps it in $OUT as $LOC_ARTIFACT and, except on a dry run, compares its
# keys with the last baseline (optional read-only lookup). Best effort: whatever happens here, the build keeps its
# status; LOC_BASELINE is only a diagnostic for result.json and the Slack notice. The Prepare baselines are
# another thing and stay as they are.
localization_baseline() { # project dir
  local dir=$1 stage_dir out logfile code
  local envs=(-e GH_TOKEN)
  [ "$LOC_ENABLED" = true ] || return 0
  if [ "$REPO" = "$LOC_HOST_REPO" ]; then log "$REPO localization baseline: skipped (host app)"; return 0; fi
  # Exact marker from the current build's compiled SDK (AndroidBuilderBatch), never cached sources.
  if ! grep -Fxq "[AndroidBuilder] LOCALIZATION_BASELINE_METHOD $LOC_METHOD" "$OUT/unity-build.log" 2> /dev/null; then
    log "$REPO localization baseline: skipped (extension SDK without ExportBaselineBatch)"; return 0
  fi
  if ! mkdir -p "$LOC_STAGING" || ! stage_dir=$(mktemp -d "$LOC_STAGING/$RUN_ID.$REPO.XXXXXX"); then
    LOC_BASELINE='{"status":"failed","reason":"no staging folder"}'
    log "$REPO localization baseline: no staging folder"; return 0
  fi
  out=$stage_dir/baseline.json
  logfile=$OUT/unity-localization-baseline.log
  [ "${SLOT:-1}" = 1 ] || envs+=(-e "GRADLE_USER_HOME=/root/.gradle/slot$SLOT" -e "UPM_CACHE_ROOT=/root/.cache/Unity/upm-slot$SLOT")
  # Short and bounded: timeout only signals its own child, never a pattern-matched kill.
  docker exec "${envs[@]}" "$CONTAINER" timeout --kill-after=30s "$LOC_TIMEOUT" \
    unity-editor -batchmode -nographics -projectPath "$dir" -buildTarget Android \
    -executeMethod "$LOC_METHOD" -baselineOut "$out" -logFile "$logfile" > "$stage_dir/stdout.log" 2>&1
  code=$?
  scrub "$logfile" "$stage_dir/stdout.log"
  LOC_BASELINE=$(timeout 120 \
    python3 -I "$TOOLS/android-builder/localization_baseline.py" run --baseline-out "$out" --log "$logfile" \
    --log "$stage_dir/stdout.log" --app "$PACKAGE" --version-code "$VERSION_CODE" --out-dir "$OUT" \
    --exit-code "$code" --dry-run "$DRY_RUN" --validate-only 2> "$stage_dir/helper.log") ||
    { LOC_BASELINE='{"status":"failed","reason":"validation helper error"}'; rm -f "$OUT/$LOC_ARTIFACT"; }
  # Optional comparison: own short deadline; failure only marks comparison unavailable, keeps artifact and keys.
  if [ "$DRY_RUN" != true ] && [ -f "$OUT/$LOC_ARTIFACT" ]; then
    local compared
    if compared=$(printf '%s' "$LOC_BASELINE" | LOCALIZATION_BASELINE_URL=$LOC_URL LOCALIZATION_BASELINE_TOKEN=$LOC_TOKEN \
        timeout --kill-after=2s 15s python3 -I "$TOOLS/android-builder/localization_baseline.py" compare-artifact \
        --app "$PACKAGE" --version-code "$VERSION_CODE" --out-dir "$OUT" 2>> "$stage_dir/helper.log") && [ -n "$compared" ]; then
      LOC_BASELINE=$compared
    else
      echo "comparison unavailable (timeout or error)" >> "$stage_dir/helper.log"
    fi
  fi
  log "$REPO localization baseline: $(tail -1 "$stage_dir/helper.log" 2> /dev/null | cut -c1-300)"
  rm -f -- "$out" "$stage_dir/stdout.log" "$stage_dir/helper.log"
  rmdir -- "$stage_dir" 2> /dev/null || true
  return 0
}

build_app() {
  local entry=$1 started t dir ps expected unity_version alias keystore current config play mapping signed expected_sha cfg
  REPO=${entry%%[@=]*} REF="" VERSION_OVERRIDE="" PACKAGE="" FROM_VERSION="" VERSION_NAME="" VERSION_CODE="" COMMIT="" PUSHED=""
  T_SYNC="" T_PREPARE="" T_BUILD="" T_UPLOAD="" T_TOTAL="" SDKS="" CONFIG="" SIGNATURE="" SYMBOLS="" ALMEDIA_KEY="" LOC_BASELINE=""
  [[ $entry == *@* ]] && { REF=${entry#*@}; REF=${REF%%=*}; }
  [[ $entry == *=* ]] && VERSION_OVERRIDE=${entry#*=}
  export REPO REF PACKAGE FROM_VERSION VERSION_NAME VERSION_CODE COMMIT PUSHED T_SYNC T_PREPARE T_BUILD T_UPLOAD T_TOTAL SDKS CONFIG SIGNATURE SYMBOLS LOC_BASELINE
  OUT=$RUN_DIR/$REPO
  export OUT
  mkdir -p "$OUT"
  dir=/data/repos/$REPO
  ps=$dir/ProjectSettings/ProjectSettings.asset
  started=$(date +%s)
  stage sync
  fail() { T_TOTAL=$(( $(date +%s) - started )); write_result failed "$1"; log "$REPO FAILED: $1"; }

  expected=$(python3 -c 'import json, sys; print(next((a["package"] for a in json.load(open(sys.argv[1]))["apps"] if a["repo"] == sys.argv[2]), ""))' \
    "$TOOLS/android-apps.json" "$REPO")
  [ -n "$expected" ] || { fail "$REPO is not in android-apps.json"; return 1; }

  if [ "$(free_gb)" -lt $(( 25 + 15 * WORKERS )) ]; then
    log "Low disk: removing Library/Bee of the projects not being built"
    local bee r
    for bee in /data/repos/*/Library/Bee; do
      r=${bee#/data/repos/}; r=${r%%/*}
      [ -e "/data/repos/.building-$r" ] || rm -rf "${bee:?}"
    done
  fi

  t=$(date +%s)
  if [ ! -d "$dir/.git" ]; then
    git_auth clone -q "https://github.com/$ORG/$REPO.git" "$dir" || { fail "git clone failed"; return 1; }
  fi
  git_auth -C "$dir" fetch -q --prune origin || { fail "git fetch failed"; return 1; }
  [ -n "$REF" ] || REF=$(git -C "$dir" symbolic-ref --short refs/remotes/origin/HEAD | sed 's#^origin/##')
  git -C "$dir" checkout -qf --detach "origin/$REF" || { fail "no branch $REF"; return 1; }
  git -C "$dir" clean -ffdq
  COMMIT=$(git -C "$dir" rev-parse --short HEAD)
  T_SYNC=$(( $(date +%s) - t ))

  unity_version=$(tr -d '\r' < "$dir/ProjectSettings/ProjectVersion.txt" | sed -n 's/^m_EditorVersion: //p')
  PACKAGE=$(tr -d '\r' < "$ps" | awk -v key='  applicationIdentifier:' \
    '$0 == key {f=1; next} f && /^    Android:/ {sub(/^    Android: ?/, ""); print; exit} f && !/^    / {exit}')
  alias=$(tr -d '\r' < "$ps" | sed -n 's/^  AndroidKeyaliasName: //p' | head -1)
  keystore=$(tr -d '\r' < "$ps" | sed -n 's/^  AndroidKeystoreName: //p' | head -1)
  current=$(tr -d '\r' < "$ps" | sed -n 's/^  bundleVersion: //p' | head -1)
  FROM_VERSION=$current
  [ "$PACKAGE" = "$expected" ] || { fail "applicationIdentifier is '$PACKAGE', android-apps.json says $expected"; return 1; }
  [ -n "$alias" ] || { fail "no AndroidKeyaliasName"; return 1; }
  case "$keystore" in *Android-Keystore/keystore.keystore*) ;; *) fail "AndroidKeystoreName must point to Android-Keystore/keystore.keystore"; return 1 ;; esac
  [ -f "$dir/Android-Keystore/keystore.keystore" ] || { fail "Android-Keystore/keystore.keystore is missing"; return 1; }
  config=$(git -C "$dir" ls-files '*PlaySmartConfig.asset' | head -1)
  if [ -n "$config" ] && grep -q '_isDevelopmentEnvironment: 1' "$dir/$config"; then
    fail "$config has _isDevelopmentEnvironment: 1"; return 1
  fi

  play=$(PLAY_ACCESS_TOKEN=$(token "$PLAY_SCOPE") python3 "$TOOLS/scripts/play_release.py" next-version-code --package "$PACKAGE" 2>&1) ||
    { fail "Play: cannot read the versionCodes: $play"; return 1; }
  VERSION_CODE=$(sed -n 's/^version_code=//p' <<< "$play")
  if [ -n "$VERSION_OVERRIDE" ]; then VERSION_NAME=$VERSION_OVERRIDE
  else VERSION_NAME=$(awk -F. -v OFS=. '{ $NF = $NF + 1; print }' <<< "$current"); fi
  [[ $VERSION_NAME =~ ^[0-9]+(\.[0-9]+)*$ ]] || { fail "bad version name '$VERSION_NAME'"; return 1; }
  perl -pi -e "s/^(  bundleVersion: )[^\r\n]*/\${1}$VERSION_NAME/; s/^(  AndroidBundleVersionCode: )[^\r\n]*/\${1}$VERSION_CODE/" "$ps"
  log "$REPO $COMMIT ($REF): $PACKAGE $current -> $VERSION_NAME ($VERSION_CODE), Unity $unity_version"
  bump_sdks "$dir" || { fail "cannot read the SDK release tags"; return 1; }
  log "$REPO SDKs: $SDKS"
  set_almedia_key "$dir" || { fail "AlmediaSettings.asset has no Android key and android-builder-almedia-key-$REPO is missing"; return 1; }

  mkdir -p "$dir/Assets/ZzAndroidBuilder/Editor"
  cp "$TOOLS/android-builder/AndroidBuilderBatch.cs" "$dir/Assets/ZzAndroidBuilder/Editor/"
  grep -qxF '/Assets/ZzAndroidBuilder*' "$dir/.git/info/exclude" || echo '/Assets/ZzAndroidBuilder*' >> "$dir/.git/info/exclude"

  stage prepare
  unity_container "$unity_version" || { fail "Unity $unity_version could not be activated"; return 1; }
  check_upload_key "$dir/Android-Keystore/keystore.keystore" "$alias" ||
    { fail "android-builder-keystore-pass does not open the $alias key of Android-Keystore/keystore.keystore"; return 1; }

  t=$(date +%s)
  unity_retry "$dir" Prepare "$OUT/unity-prepare.log" prepared
  prepared ||
    { fail "Force Resolve or Prepare Release failed: $(unity_error "$OUT/unity-prepare.log"), see unity-prepare.log"; return 1; }
  T_PREPARE=$(( $(date +%s) - t ))

  stage build
  t=$(date +%s)
  rm -f "$OUT/$PACKAGE.aab"
  local -a baseline_probe=()
  if [ "$LOC_ENABLED" = true ] && [ "$REPO" != "$LOC_HOST_REPO" ]; then
    local -x AB_LOCALIZATION_BASELINE_PROBE=true
    baseline_probe+=(AB_LOCALIZATION_BASELINE_PROBE)
  fi
  unity_retry "$dir" Build "$OUT/unity-build.log" built AB_KS_PASS AB_KA_PASS "${baseline_probe[@]}"
  built || { fail "build failed: $(unity_error "$OUT/unity-build.log"), see unity-build.log"; return 1; }
  T_BUILD=$(( $(date +%s) - t ))

  stage check
  # Release checks: what Unity was told (CONFIG line), what the SDK gate saw, then the AAB itself.
  cfg=$(grep -o '\[AndroidBuilder\] CONFIG .*' "$OUT/unity-build.log" | head -1)
  for want in development=False backend=IL2CPP il2cpp=Release pinning=on; do
    [[ " $cfg " == *" $want "* ]] || { fail "not a release build: no $want in '$cfg'"; return 1; }
  done
  [[ $cfg == *" archs="*ARM64* ]] || { fail "no ARM64 in '$cfg'"; return 1; }
  [[ $cfg == *" il2cppWas=Release "* ]] || log "$REPO IL2CPP was '$(sed -n 's/.* il2cppWas=\([^ ]*\).*/\1/p' <<< "$cfg")' in the project, built as Release"
  CONFIG="IL2CPP Release, $(sed -n 's/.* archs=\([^ ]*\).*/\1/p' <<< "$cfg")"
  grep -q '\[Obfuscation\] Metadata gate passed' "$OUT/unity-build.log" || { fail "the SDK metadata gate did not pass, see unity-build.log"; return 1; }
  docker exec "$CONTAINER" bash -c "$JDK/bin/java -jar $BUNDLETOOL dump manifest --bundle \"\$0\"" "$OUT/$PACKAGE.aab" \
    > "$OUT/AndroidManifest.xml" 2> "$OUT/bundletool.log" || { fail "bundletool cannot read the AAB, see bundletool.log"; return 1; }
  python3 "$TOOLS/android-builder/check_aab.py" --aab "$OUT/$PACKAGE.aab" --manifest "$OUT/AndroidManifest.xml" \
    --package "$PACKAGE" --version-name "$VERSION_NAME" --version-code "$VERSION_CODE" > "$OUT/checks.txt" 2>&1 ||
    { fail "release checks failed: $(grep FAIL "$OUT/checks.txt" | sed 's/^FAIL //' | paste -sd ';' -)"; return 1; }

  signed=$(docker exec "$CONTAINER" "$KEYTOOL" -printcert -jarfile "$OUT/$PACKAGE.aab" | sed -n 's/^[[:space:]]*SHA256: //p' | head -1)
  expected_sha=$(docker exec -e AB_KS_PASS "$CONTAINER" "$KEYTOOL" -list -v -keystore "$dir/Android-Keystore/keystore.keystore" \
    -alias "$alias" -storepass:env AB_KS_PASS | sed -n 's/^[[:space:]]*SHA256: //p' | head -1)
  [ -n "$signed" ] && [ "$signed" = "$expected_sha" ] ||
    { fail "the AAB is signed with '$signed', the upload key certificate is '$expected_sha'"; return 1; }
  SIGNATURE="${signed:0:11}...${signed: -5}"
  log "$REPO signed with the upload key $SIGNATURE, $CONFIG, checks: $(grep -c '^ok' "$OUT/checks.txt") ok"
  localization_baseline "$dir" || true
  [ "$DRY_RUN" = true ] || stage upload
  if [ "$DRY_RUN" = true ]; then
    SYMBOLS="$(find "$OUT" -maxdepth 1 -name '*.symbols.zip' -printf '%f ' 2>/dev/null)not uploaded (dry run)"
  else
    upload_symbols "$dir"
  fi
  log "$REPO symbols: $SYMBOLS"
  mapping=$(find "$dir/Library/Bee" -path '*outputs/mapping/release/mapping.txt' 2>/dev/null | head -1)
  [ -z "$mapping" ] || cp "$mapping" "$OUT/mapping.txt"

  if [ "$DRY_RUN" = true ]; then
    PUSHED="dry run"
  else
    t=$(date +%s)
    git -C "$dir" log -1 --format='%s (%h)' > "$OUT/notes.txt"
    PLAY_ACCESS_TOKEN=$(token "$PLAY_SCOPE") python3 "$TOOLS/scripts/play_release.py" upload --package "$PACKAGE" \
      --aab "$OUT/$PACKAGE.aab" --version-code "$VERSION_CODE" --release-name "$VERSION_NAME ($VERSION_CODE)" \
      --notes-file "$OUT/notes.txt" --mapping "$OUT/mapping.txt" > "$OUT/upload.log" 2>&1 ||
      { scrub "$OUT/upload.log"; fail "upload to the internal track failed, see upload.log"; return 1; }
    scrub "$OUT/upload.log"
    T_UPLOAD=$(( $(date +%s) - t ))
    commit_and_push "$dir"
  fi

  rm -rf "$dir/Assets/ZzAndroidBuilder" "$dir/Assets/ZzAndroidBuilder.meta"
  git -C "$dir" status --porcelain > "$OUT/left-out.txt"
  git -C "$dir" reset -q --hard
  git -C "$dir" clean -ffdq
  T_TOTAL=$(( $(date +%s) - started ))
  write_result ok ""
  log "$REPO done in $(( T_TOTAL / 60 )) min (prepare $(( T_PREPARE / 60 )), build $(( T_BUILD / 60 ))), pushed: $PUSHED"
}

# Commits the version bump, the Android Resolver output and the font subsets on the branch that was built.
# When that branch refuses the push (protected, or it moved during the build), the commit goes to its own branch.
commit_and_push() {
  local dir=$1 path branch name
  rm -rf "$dir/Assets/ZzAndroidBuilder" "$dir/Assets/ZzAndroidBuilder.meta"
  git -C "$dir" add -- ProjectSettings/ProjectSettings.asset Packages/manifest.json
  for path in ProjectSettings/AndroidResolverDependencies.xml Assets/Plugins/Android Packages/packages-lock.json; do
    [ -e "$dir/$path" ] && git -C "$dir" add -A -- "$path"
  done
  git -C "$dir" add -A -- ':(glob)Assets/**/*.ttf' ':(glob)Assets/**/*.otf' 2> /dev/null
  # Fonts regenerated by Prepare Release: the TMP assets must follow their new subset, and the fallbacks list.
  [ -d "$dir/Assets/Fonts/PlaySmartCJK" ] && git -C "$dir" add -A -- Assets/Fonts/PlaySmartCJK
  git -C "$dir" add -u -- ':(glob)Assets/**/TMP Settings.asset' 2> /dev/null
  git -C "$dir" reset -q -- ':(glob)**/crashlytics_build_id.xml' 2> /dev/null   # new id at every build
  if git -C "$dir" diff --cached --quiet; then PUSHED="nothing to commit"; return 0; fi
  name=$(python3 -c 'import json, sys; print(next(a["name"] for a in json.load(open(sys.argv[1]))["apps"] if a["repo"] == sys.argv[2]))' \
    "$TOOLS/android-apps.json" "$REPO")
  git -C "$dir" commit -q -m "chore(release): $name $VERSION_NAME ($VERSION_CODE) [skip actions]" \
    -m "Built and released on internal testing by the android-builder VM, run $RUN_ID."
  COMMIT=$(git -C "$dir" rev-parse --short HEAD)
  if git_auth -C "$dir" push -q origin "HEAD:refs/heads/$REF" 2> "$OUT/push.log"; then
    PUSHED=$REF
  else
    branch="android-builder/$VERSION_NAME-$VERSION_CODE"
    if git_auth -C "$dir" push -q origin "HEAD:refs/heads/$branch" 2>> "$OUT/push.log"; then PUSHED=$branch
    else PUSHED="push failed, see push.log"; fi
  fi
  scrub "$OUT/push.log"
}

summary() {
  python3 - "$RUN_DIR" "$RUN_ID" "$DRY_RUN" > "$RUN_DIR/summary.txt" <<'PY'
import glob, json, os, sys
run_dir, run_id, dry = sys.argv[1:4]
print(f"android-builder run {run_id}" + (" (dry run: no upload, no commit)" if dry == "true" else ""))
for path in sorted(glob.glob(os.path.join(run_dir, "*", "result.json"))):
    r = json.load(open(path))
    m = lambda k: f"{int(r[k]) / 60:.1f}" if r.get(k) else "-"
    line = f"{r['status']:6} {r['repo']}: {r['package']} {r['version_name']} ({r['version_code']}) from {r['ref']}@{r['commit']}"
    line += f", sync {m('t_sync')} + prepare {m('t_prepare')} + build {m('t_build')} + upload {m('t_upload')} = {m('t_total')} min"
    if r.get("config"):
        line += f", {r['config']}, key {r['signature']}, symbols {r['symbols']}"
    if r.get("sdks"):
        line += f", {r['sdks']}"
    if r.get("pushed"):
        line += f", commit: {r['pushed']}"
    if r.get("message"):
        line += f" -- {r['message']}"
    print(line)
PY
  cat "$RUN_DIR/summary.txt"
}

run_started=$(date +%s)
DRY_RUN=$(param android-dry-run); [ "$DRY_RUN" = true ] || DRY_RUN=false
WORKERS=$(param android-workers)
[[ $WORKERS =~ ^[1-4]$ ]] || WORKERS=1
entries=$(param android-apps)
[ "$entries" != all ] || entries=$(python3 -c 'import json, sys; print(" ".join(a["repo"] for a in json.load(open(sys.argv[1]))["apps"]))' "$TOOLS/android-apps.json")
AB_REQUESTED_BY=$(param android-requested-by) AB_SOURCE=$(param android-source)
AB_MACHINE_TYPE=$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/machine-type | sed 's#.*/##')
AB_TOOLS=$(git -C "$TOOLS/.." rev-parse --short HEAD 2> /dev/null)
AB_STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ) AB_RUN_LOG=/data/runs/$RUN_ID.log AB_FINISHED_AT=""
export RUN_ID RUN_DIR BUCKET DRY_RUN WORKERS AB_REQUESTED_BY AB_SOURCE AB_MACHINE_TYPE AB_TOOLS AB_STARTED_AT AB_RUN_LOG AB_FINISHED_AT
tr ' ' '\n' <<< "$entries" | sed '/^$/d' > "$RUN_DIR/entries"
[ -f "/data/runs/$RUN_ID.request.json" ] && cp "/data/runs/$RUN_ID.request.json" "$RUN_DIR/request.json"
log "Run $RUN_ID: $entries (dry run: $DRY_RUN, $WORKERS at a time, $(nproc) vCPU, asked by ${AB_REQUESTED_BY:-?} from ${AB_SOURCE:-cli}), $(free_gb) GB free on /data"
# The app list of the back office's launch form.
gcloud storage cp --quiet "$TOOLS/android-apps.json" "$BUCKET/catalog/android-apps.json" > /dev/null 2>&1 || log "catalog not copied to $BUCKET"
publish_status
( while sleep 60; do publish_status; done ) > /dev/null 2>&1 &
HEARTBEAT=$!
git config --global user.name "Play Smart Android builder"
git config --global user.email "ps-android-internal@$PROJECT.iam.gserviceaccount.com"
trap 'return_licenses; kill $HEARTBEAT 2> /dev/null' EXIT

secrets_ok=true
load_secrets || secrets_ok=false
# Opt-in post-build localization baseline: instance metadata only. The lookup and its bearer are read only when
# the run can release, never on a dry run; neither is ever logged or exported.
LOC_ENABLED=$(md android-localization-baseline); [ "$LOC_ENABLED" = true ] || LOC_ENABLED=false
if [ "$LOC_ENABLED" = true ] && [ "$DRY_RUN" != true ]; then
  LOC_URL=$(md android-localization-baseline-url)
  [ -z "$LOC_URL" ] || LOC_TOKEN=$(secret localization-baseline-token)
fi
[ "$LOC_ENABLED" != true ] || log "Post-build localization baseline on (comparison $([ -n "$LOC_URL" ] && echo configured || echo off))"
return_licenses                     # a crashed run may have left an activated container
rm -f /data/repos/.building-*
declare -a SLOT_PID=()
for entry in $entries; do
  REPO=${entry%%[@=]*}; OUT=$RUN_DIR/$REPO; export REPO OUT
  if [ "$secrets_ok" != true ]; then
    mkdir -p "$OUT"; write_result failed "secrets missing in Secret Manager, see run.log"; continue
  fi
  slot=""
  while [ -z "$slot" ]; do
    for i in $(seq 1 "$WORKERS"); do
      pid=${SLOT_PID[$i]:-}
      if [ -z "$pid" ] || ! kill -0 "$pid" 2> /dev/null; then slot=$i; break; fi
    done
    [ -n "$slot" ] || wait -n 2> /dev/null || true
  done
  if [ $(( DEADLINE - $(date +%s) )) -lt "$APP_MIN_TIME" ]; then
    mkdir -p "$OUT"; write_result skipped "time guard: not enough time left in this run"; continue
  fi
  (
    SLOT=$slot
    touch "/data/repos/.building-$REPO"
    build_app "$entry"
    rm -f "/data/repos/.building-$REPO"
  ) &
  SLOT_PID[$slot]=$!
  log "$REPO started in slot $slot"
done
# Only the build slots: a bare wait also waits for the heartbeat, which never ends (run 20261211-164843
# hung after its last app until the heartbeat was killed).
for pid in "${SLOT_PID[@]}"; do wait "$pid" 2> /dev/null || true; done

return_licenses
kill $HEARTBEAT 2> /dev/null
trap - EXIT
summary
log "Run finished in $(( ($(date +%s) - run_started) / 60 )) min, $(free_gb) GB free on /data"
AB_FINISHED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ) publish_status
cp "/data/runs/$RUN_ID.log" "$RUN_DIR/run.log" 2>/dev/null
scrub "$RUN_DIR/run.log"
gcloud storage rsync -r "$RUN_DIR" "$BUCKET/$RUN_ID" --quiet > /dev/null 2>&1 || log "copy to $BUCKET failed"
