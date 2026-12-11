#!/bin/bash
# Stores the android-builder secrets in Secret Manager (project steadfast-karma-433913-r9).
# Run it yourself in a terminal with gcloud signed in. Every value is read without echo and piped
# straight to gcloud: nothing is written to disk or shown. An empty answer keeps the current value.
# The keystore password is checked against the upload key before it is stored.
set -euo pipefail
P=steadfast-karma-433913-r9
HERE=$(cd "$(dirname "$0")" && pwd)
KS=${KS:-$HERE/../../../playsmart-knife-king/Android-Keystore/keystore.keystore}
KEYTOOL=$(command -v keytool || echo /Applications/Unity/Hub/Editor/6000.3.10f1/PlaybackEngines/AndroidPlayer/OpenJDK/bin/keytool)

store() { # name, value
  printf '%s' "$2" | gcloud secrets versions add "android-builder-$1" --project "$P" --data-file=- > /dev/null
  echo "  stored android-builder-$1"
}
ask() { # name, prompt
  local value
  read -rsp "$2: " value; echo
  if [ -n "$value" ]; then store "$1" "$value"; else echo "  kept android-builder-$1"; fi
}

read -rsp "Upload keystore password (Enter to skip): " PS_KS_PASS; echo
if [ -n "$PS_KS_PASS" ]; then
  [ -f "$KS" ] || { echo "Keystore not found at $KS (set KS=...)" >&2; exit 1; }
  export PS_KS_PASS
  "$KEYTOOL" -list -keystore "$KS" -alias smartplay -storepass:env PS_KS_PASS > /dev/null 2>&1 ||
    { echo "Wrong keystore password: nothing stored." >&2; exit 1; }
  store keystore-pass "$PS_KS_PASS"
  read -rsp "Key alias password (Enter if the same): " PS_KA_PASS; echo
  store keyalias-pass "${PS_KA_PASS:-$PS_KS_PASS}"
  unset PS_KS_PASS PS_KA_PASS
fi

ask unity-email "Unity account email (the CI one, no 2FA)"
ask unity-password "Unity account password"
ask unity-serial "Unity Pro serial"
ask github-token "GitHub token, Dolly-PlaySmart repos, Contents read and write"
ask slack-webhook "Incoming webhook URL of #playsmart-builds"
echo "Done."
