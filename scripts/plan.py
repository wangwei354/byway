"""Works out what a release tag builds, as GitHub Actions step outputs.

usage: plan.py <tag> <repo> <test>

Tags are core-v<version>, desktop-v<version>, android-v<version> and server-type<N>-v<version>,
where the version is <yy>.<mdd>.<n>. <test> is true for a test release, which only the desktop
app has. The apps build with the core core-latest names; the Android app also builds from the
source of the core, at its own tag.
"""

import json
import re
import sys
import urllib.request

LINUX = [{"runner": "ubuntu-latest", "target": "all"}]
DESKTOP = [
    {"runner": "windows-latest", "target": "windows-x64"},
    {"runner": "macos-latest", "target": "macos-arm64"},
    {"runner": "ubuntu-22.04", "target": "linux-x64"},
    {"runner": "ubuntu-22.04-arm", "target": "linux-arm64"},
]
ANDROID = [{"runner": "ubuntu-latest", "target": "android-arm64"}]
CORE_VERSION_URL = "https://github.com/{repo}/releases/download/core-latest/version.txt"


def main(tag, repo, test):
    m = re.fullmatch(r"(core|desktop|android|server-type([1-9][0-9]*))-(v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))", tag)
    if not m:
        sys.exit(f"{tag} is not a release tag")
    product, version = m.group(1), m.group(3)
    if test == "true" and product != "desktop":
        sys.exit(f"{tag}: only the desktop app has test releases")
    out = {"tag": tag, "product": product, "version": version, "app_version": version[1:], "core_version": ""}
    if product == "core":
        out.update(source="SRC_CORE", matrix=LINUX)
    elif product in ("desktop", "android"):
        with urllib.request.urlopen(CORE_VERSION_URL.format(repo=repo), timeout=30) as response:
            out["core_version"] = response.read().decode().strip()
        if product == "desktop":
            out.update(source="SRC_DESKTOP", matrix=DESKTOP)
        else:
            out.update(source="SRC_ANDROID", matrix=ANDROID)
    else:
        out.update(source=f"SRC_SERVER_TYPE{m.group(2)}", matrix=LINUX)
    for key, value in out.items():
        print(f"{key}={json.dumps(value) if key == 'matrix' else value}")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("usage: plan.py <tag> <repo> <test>")
    main(*sys.argv[1:])
