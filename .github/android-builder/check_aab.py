#!/usr/bin/env python3
"""Release checks on the final AAB, read from the artifact itself rather than from the project settings.

Usage: check_aab.py --aab X.aab --manifest manifest.xml --package P --version-name N --version-code C
manifest.xml is the output of `bundletool dump manifest --bundle X.aab`.
Prints one line per check and exits 1 if any check fails.
"""
import argparse
import sys
import xml.etree.ElementTree as ET
import zipfile

A = "{http://schemas.android.com/apk/res/android}"
UNITY_METADATA_MAGIC = bytes([0xAF, 0x1B, 0xB1, 0xFA])
NSC = "base/res/xml/playsmart_network_security_config.xml"


def main() -> int:
    p = argparse.ArgumentParser()
    for name in ("aab", "manifest", "package", "version-name", "version-code"):
        p.add_argument("--" + name, required=True)
    args = p.parse_args()

    root = ET.parse(args.manifest).getroot()
    app = root.find("application")
    names = set(zipfile.ZipFile(args.aab).namelist())
    z = zipfile.ZipFile(args.aab)
    results = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        results.append(ok)
        print(f"{'ok  ' if ok else 'FAIL'} {label}" + (f": {detail}" if detail else ""))

    check("package", root.get("package") == args.package, root.get("package") or "none")
    check("versionCode", root.get(A + "versionCode") == args.version_code, root.get(A + "versionCode") or "none")
    check("versionName", root.get(A + "versionName") == args.version_name, root.get(A + "versionName") or "none")
    check("not debuggable", app is not None and app.get(A + "debuggable") != "true")

    check("IL2CPP ARM64", "base/lib/arm64-v8a/libil2cpp.so" in names)
    abis = sorted({n.split("/")[2] for n in names if n.startswith("base/lib/") and n.count("/") >= 3})
    print(f"     ABIs: {', '.join(abis) or 'none'}")

    meta = "base/assets/bin/Data/Managed/Metadata/global-metadata.dat"
    encrypted = meta in names and z.open(meta).read(4) != UNITY_METADATA_MAGIC
    check("IL2CPP metadata encrypted", encrypted)

    nsc_attr = app.get(A + "networkSecurityConfig") if app is not None else None
    nsc = z.read(NSC).decode("latin1") if NSC in names else ""
    pins = nsc.count("SHA-256")
    check("certificate pins", bool(nsc_attr) and "pin-set" in nsc and pins >= 2, f"{nsc_attr}, {pins} pins")

    queries = root.find("queries")
    packages = [q.get(A + "name") for q in queries.findall("package")] if queries is not None else []
    check("<queries>", queries is not None and len(packages) > 0, f"{len(packages)} packages")

    deeplink = False
    # The SDK puts the filter on the launcher activity, or on the launcher activity-alias when the game
    # launches through one (Mahjong Mania, Riddle Rails).
    components = [*app.iter("activity"), *app.iter("activity-alias")] if app is not None else []
    for activity in components:
        for f in activity.findall("intent-filter"):
            actions = {a.get(A + "name") for a in f.findall("action")}
            categories = {c.get(A + "name") for c in f.findall("category")}
            schemes = {d.get(A + "scheme") for d in f.findall("data")}
            if "android.intent.action.VIEW" in actions and "android.intent.category.BROWSABLE" in categories \
                    and args.package in schemes:
                deeplink = True
    check("deeplink filter", deeplink, f"scheme {args.package}")

    symbols = any(n.startswith("BUNDLE-METADATA/com.android.tools.build.debugsymbols/") for n in names)
    print(f"     native debug symbols in the bundle: {'yes' if symbols else 'no'}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
