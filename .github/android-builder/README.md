# android-builder

On-demand Google Cloud VM that builds the Play Smart Android apps and releases them on the internal track.
It replaces the GitHub Actions build (the Actions budget stays at $0).

```bash
.github/android-builder/build playsmart-knife-king
.github/android-builder/build playsmart-app@Release/1.4.1
.github/android-builder/build --dry-run all
```

- `build`: the trigger. Starts the VM with the app list, waits for it to power off, prints the summary.
- `startup.sh`: the VM startup script (instance metadata). Fetches this folder and runs `run.sh`.
- `run.sh`: per app: sync, versionCode from Play, version bump, Force Resolve, Prepare Release, signed AAB,
  upload key check, upload to internal, commit `[skip actions]`.
- `AndroidBuilderBatch.cs`: the Unity batchmode entry points, copied into each project for the build only.
- `set-secrets.sh`: run by Ayrton in his own terminal to store the passwords and tokens in Secret Manager.

Runbook, costs and setup: dolly-docs `play-smart/android-releases/android-builder.md`.
