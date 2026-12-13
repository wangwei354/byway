"""Works out what a release tag builds, as GitHub Actions step outputs.

usage: plan.py <tag> <repo> <test>

Tags are core-v<version>, desktop-v<version> and android-v<version>, where the version is
<yy>.<mdd>.<n>. <test> is true for a test release, which only the desktop app has.
Series selection is unified through releases.CORE_SERIES / releases.DESKTOP_SERIES:
  - desktop s1 reads core-latest/version.txt (format 1)
  - desktop s2 reads core-latest/version-s2.txt (format 2)
  - android builds in the latest core, core-latest/version-s2.txt (independent of desktop series)
"""

import json
import re
import sys
import urllib.request

from releases import (
    CORE_SERIES,
    DESKTOP_SERIES,
    core_series_for,
    desktop_series_for,
)

LINUX = [{"runner": "ubuntu-latest", "target": "all"}]
DESKTOP = [
    {"runner": "windows-latest", "target": "windows-x64"},
    {"runner": "macos-latest", "target": "macos-arm64"},
    {"runner": "ubuntu-22.04", "target": "linux-x64"},
    {"runner": "ubuntu-22.04-arm", "target": "linux-arm64"},
]
ANDROID = [{"runner": "ubuntu-latest", "target": "android-arm64"}]
CORE_FEED_URL = "https://github.com/{repo}/releases/download/core-latest/{feed_file}"
ANDROID_CORE_FEED = "version-s2.txt"


def parse_core_version_tuple(version_text):
    m = re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version_text.strip())
    if not m:
        return None
    return tuple(int(part) for part in m.groups())


def core_feed_for_desktop_series(series_id):
    for cid, feed_file, _, active, _ in CORE_SERIES:
        if cid == series_id:
            if not active:
                sys.exit(f"core series {series_id} is retired")
            return feed_file
    sys.exit(f"no core series defined for desktop series {series_id}")


def fetch_core_version(repo, feed_file):
    url = CORE_FEED_URL.format(repo=repo, feed_file=feed_file)
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read().decode().strip()


def plan_release(tag, repo, test, *, fetch_fn=fetch_core_version):
    m = re.fullmatch(r"(core|desktop|android)-(v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))", tag)
    if not m:
        sys.exit(f"{tag} is not a release tag")
    product, version = m.group(1), m.group(2)
    version_tuple = (int(m.group(3)), int(m.group(4)), int(m.group(5)))
    if test == "true" and product != "desktop":
        sys.exit(f"{tag}: only the desktop app has test releases")

    out = {
        "tag": tag,
        "product": product,
        "version": version,
        "app_version": version[1:],
        "series": "",
        "payload_format": "",
        "core_version": "",
    }
    if product == "core":
        series_id, _, active, payload_format = core_series_for(version_tuple)
        if not active:
            sys.exit(f"{tag}: core series {series_id} is retired")
        out.update(source="SRC_CORE", matrix=LINUX, series=series_id, payload_format=str(payload_format))
    elif product == "desktop":
        series_id, active, payload_format, _, _, _ = desktop_series_for(version_tuple, DESKTOP_SERIES)
        if not active:
            sys.exit(f"{tag}: desktop series {series_id} is retired")
        feed_file = core_feed_for_desktop_series(series_id)
        core_ver = fetch_fn(repo, feed_file)
        core_tuple = parse_core_version_tuple(core_ver)
        if core_tuple is None:
            sys.exit(f"{tag}: core-latest/{feed_file} returned invalid version {core_ver!r}")
        core_series_id, _, _, core_format = core_series_for(core_tuple)
        if core_series_id != series_id or core_format != payload_format:
            sys.exit(
                f"{tag}: core-latest/{feed_file} returned {core_ver} (series {core_series_id}, format {core_format}), "
                f"expected series {series_id} format {payload_format}"
            )
        out.update(
            source="SRC_DESKTOP",
            matrix=DESKTOP,
            series=series_id,
            payload_format=str(payload_format),
            core_version=core_ver,
        )
    else:
        core_ver = fetch_fn(repo, ANDROID_CORE_FEED)
        if parse_core_version_tuple(core_ver) is None:
            sys.exit(f"{tag}: core-latest/{ANDROID_CORE_FEED} returned invalid version {core_ver!r}")
        out.update(source="SRC_ANDROID", matrix=ANDROID, core_version=core_ver)
    return out


def main(tag, repo, test):
    out = plan_release(tag, repo, test)
    for key, value in out.items():
        print(f"{key}={json.dumps(value) if key == 'matrix' else value}")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("usage: plan.py <tag> <repo> <test>")
    main(*sys.argv[1:])
