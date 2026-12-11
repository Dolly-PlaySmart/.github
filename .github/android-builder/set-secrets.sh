#!/bin/bash
# Stores the android-builder secrets in Secret Manager (project steadfast-karma-433913-r9).
# Run it yourself in a terminal with gcloud signed in. Every value is read without echo and piped
# straight to gcloud: nothing is written to disk or shown. An empty answer keeps the current value.
# The keystore password is checked against the upload key before it is stored. There is no separate
# key alias password: the keystore is PKCS12, so the builder uses the keystore password for the key.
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
  # The upload keystore is PKCS12: one password opens the store and the key. Signing a throwaway zip
  # is the check that reads the private key (keytool ignores -keypass on PKCS12).
  TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
  (cd "$TMP" && echo x > a.txt && zip -q t.zip a.txt)
  "$(dirname "$KEYTOOL")/jarsigner" -keystore "$KS" -storepass:env PS_KS_PASS -keypass:env PS_KS_PASS "$TMP/t.zip" smartplay > "$TMP/err" 2>&1 ||
    { echo "The keystore password does not open the smartplay key: nothing stored." >&2; grep -i error "$TMP/err" >&2; exit 1; }
  store keystore-pass "$PS_KS_PASS"
  unset PS_KS_PASS
fi

ask unity-email "Unity account email (the CI one, no 2FA)"
ask unity-password "Unity account password"
ask unity-serial "Unity Pro serial"
ask github-token "GitHub token, Dolly-PlaySmart repos, Contents read and write"
ask slack-webhook "Incoming webhook URL of #playsmart-builds"
ask almedia-key-playsmart-knife-king "Knife King Almedia (Freecash) Android integration key"
echo "Done."
