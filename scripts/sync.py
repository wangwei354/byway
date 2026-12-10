"""Points the fixed releases of a product at its newest eligible version, or withdraws one.

usage: sync.py <repo> <product> [--withdraw <tag>]
       sync.py <repo> core --latest-core-baseline
       sync.py <repo> android --check-series <tag> <feed_file>
       sync.py <repo> android --protected-releases

Each fixed release follows from the version releases alone, never from what it currently
holds, so running this again repairs a channel left half-written, and runs that overlap end the
same. Only complete releases count (see releases.complete). A desktop release is a final
release, a test release (a pre-release whose update.json is marked fork.test) or a withdrawn
one (a pre-release without that mark), which no channel points at. An Android release is a
final release or a withdrawn one (a pre-release).

  core-latest      version.txt: the newest complete core version
  desktop-updater  update.json: that of the newest final or test desktop release
                   version.txt, byway-desktop-install-linux.sh: those of the newest final one
  android-updater  per-series version feed files (see ANDROID_SERIES): each active series gets
                   the newest complete final Android version in its half-open version interval,
                   or has its feed file removed when none exists; retired series always have
                   their feed file removed.

Withdrawing marks a final desktop or Android release as a pre-release (idempotently if already
withdrawn), then syncs.
"""

import json
import re
import sys

from releases import (
    DEBRAND_FIRST_VERSION,
    api,
    assets,
    complete,
    digest,
    download,
    releases,
    sha256,
    upload,
)

VERSION = r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
INSTALLER = "byway-desktop-install-linux.sh"
CHANNELS = {
    "core-latest": ("core", "Newest version of byway-core."),
    "desktop-updater": ("desktop", "Update feed of byway-desktop."),
    "android-updater": ("android", "Update feed of byway-android."),
}
APPS = ("desktop", "android")

# Reserved for Stage 2 CVR rename: mirrors ANDROID_SERIES if a new core-latest feed file
# (e.g. version-s2.txt) is introduced alongside version.txt.
CORE_SERIES = (
    ("version.txt", (0, 0, 0), True),
)

# Ordered Android installation series: (feed_file, min_version, active).
# Each entry owns [min_version, next_min_version). Retiring an older series sets active=False
# while preserving its version boundary so historic tags never reclassify into a later series.
ANDROID_SERIES = (
    ("version.txt", (0, 0, 0), False),
    ("version-s2.txt", (26, 1126, 15), True),
)


def parse_version_tag(product, tag):
    m = re.fullmatch(f"{product}-{VERSION}", tag)
    if not m:
        return None
    return tuple(int(part) for part in m.groups())


def android_series_bounds(series=ANDROID_SERIES):
    """Yields (feed_file, lower, upper, active) tuples with half-open bounds [lower, upper)."""
    for idx, (feed_file, lower, active) in enumerate(series):
        upper = series[idx + 1][1] if idx + 1 < len(series) else None
        yield feed_file, lower, upper, active


def android_series_for(version, series=ANDROID_SERIES):
    """Returns (feed_file, active) for the unique interval containing version."""
    for feed_file, lower, upper, active in android_series_bounds(series):
        if version >= lower and (upper is None or version < upper):
            return feed_file, active
    raise ValueError(f"version {version} does not fall into any Android series")


def check_android_series(tag, expected_feed, series=ANDROID_SERIES):
    version = parse_version_tag("android", tag)
    if version is None:
        sys.exit(f"{tag} is not an android release tag")
    actual_feed, active = android_series_for(version, series)
    if not active:
        sys.exit(f"{tag} belongs to retired series {actual_feed}")
    if actual_feed != expected_feed:
        sys.exit(f"{tag} maps to {actual_feed}, expected {expected_feed}")
    print(f"{tag} -> {actual_feed} (active)")


def versions(repo, all_releases, product):
    """(version, release) of the published releases of a product, newest first."""
    found = []
    for release in all_releases:
        parsed = parse_version_tag(product, release["tag_name"])
        if parsed is not None and not release["draft"]:
            found.append((parsed, release))
    return sorted(found, key=lambda item: item[0], reverse=True)


def latest_core_baseline(repo, all_releases, min_version=DEBRAND_FIRST_VERSION):
    """Returns the highest complete core-v* tag >= min_version, or None if none exists."""
    for version, release in versions(repo, all_releases, "core"):
        if version < min_version:
            continue
        if release.get("prerelease"):
            continue
        if complete(repo, release):
            return release["tag_name"]
    return None


def channel(repo, all_releases, tag):
    for release in all_releases:
        if release["tag_name"] == tag:
            return release
    _, description = CHANNELS[tag]
    created = api(
        f"repos/{repo}/releases",
        "POST",
        {"tag_name": tag, "name": tag, "body": description, "prerelease": True, "make_latest": "false"},
    )
    all_releases.append(created)
    return created


def write(repo, release, name, data):
    """Replaces a channel file when it differs: the new copy goes up under a temporary name and
    takes the name once the old one is gone, so the file is missing only for that moment."""
    files = assets(repo, release["id"])
    current = files.get(name)
    if current is not None and digest(repo, current) == sha256(data):
        print(f"{release['tag_name']}/{name} is current")
        return
    staged = f"{name}.next"
    if staged in files:
        api(f"repos/{repo}/releases/assets/{files[staged]['id']}", "DELETE")
    new = upload(repo, release["id"], staged, data)
    if current is not None:
        api(f"repos/{repo}/releases/assets/{current['id']}", "DELETE")
    api(f"repos/{repo}/releases/assets/{new['id']}", "PATCH", {"name": name})
    written = assets(repo, release["id"]).get(name)
    if written is None or digest(repo, written) != sha256(data):
        sys.exit(f"{release['tag_name']}/{name} did not read back as written")
    print(f"{release['tag_name']}/{name} updated")


def remove_asset_if_present(repo, target, base_name):
    if target is None:
        return
    files = assets(repo, target["id"])
    for name in (base_name, f"{base_name}.next"):
        if name in files:
            api(f"repos/{repo}/releases/assets/{files[name]['id']}", "DELETE")
            print(f"{target['tag_name']}/{name} removed")


def desktop_state(repo, release, files):
    if not release["prerelease"]:
        return "final"
    if "update.json" not in files:
        return "withdrawn"
    update = json.loads(download(repo, files["update.json"]))
    return "test" if update.get("fork", {}).get("test") else "withdrawn"


def sync_core(repo, all_releases):
    for version, release in versions(repo, all_releases, "core"):
        if release.get("prerelease"):
            continue
        if complete(repo, release):
            text = release["tag_name"][len("core-"):] + "\n"
            write(repo, channel(repo, all_releases, "core-latest"), "version.txt", text.encode())
            return
        print(f"{release['tag_name']} is incomplete, skipped")

    # Distinguish initial bootstrap (no existing channel file) from a broken/stale channel pointer.
    target = next((r for r in all_releases if r["tag_name"] == "core-latest"), None)
    if target is not None:
        target_files = assets(repo, target["id"])
        if "version.txt" in target_files:
            existing = download(repo, target_files["version.txt"]).decode("utf-8", errors="replace").strip()
            sys.exit(
                f"core-latest/version.txt currently points to {existing!r}, but no complete core release exists"
            )
    print("no complete core release")


def sync_desktop(repo, all_releases):
    feed = final = None
    for version, release in versions(repo, all_releases, "desktop"):
        if feed and final:
            break
        if not complete(repo, release):
            print(f"{release['tag_name']} is incomplete, skipped")
            continue
        files = assets(repo, release["id"])
        state = desktop_state(repo, release, files)
        if state == "withdrawn":
            continue
        if feed is None:
            feed = files
        if final is None and state == "final":
            final = (release, files)
    if feed is None:
        print("no complete desktop release")
        return
    target = channel(repo, all_releases, "desktop-updater")
    write(repo, target, "update.json", download(repo, feed["update.json"]))
    if final is None:
        print("no final desktop release yet: version.txt and the installer are left as they are")
        return
    release, files = final
    write(repo, target, "version.txt", (release["tag_name"][len("desktop-v"):] + "\n").encode())
    write(repo, target, INSTALLER, download(repo, files[INSTALLER]))


def sync_android(repo, all_releases, series=ANDROID_SERIES):
    android_versions = versions(repo, all_releases, "android")
    target = next((r for r in all_releases if r["tag_name"] == "android-updater"), None)

    for feed_file, lower, upper, active in android_series_bounds(series):
        if not active:
            remove_asset_if_present(repo, target, feed_file)
            continue

        chosen = None
        for version, release in android_versions:
            if version < lower or (upper is not None and version >= upper):
                continue
            if release["prerelease"]:
                continue
            if not complete(repo, release):
                print(f"{release['tag_name']} is incomplete, skipped")
                continue
            chosen = release
            break

        if chosen is not None:
            if target is None:
                target = channel(repo, all_releases, "android-updater")
            text = chosen["tag_name"][len("android-v"):] + "\n"
            write(repo, target, feed_file, text.encode())
        else:
            print(f"no complete final Android release for {feed_file}")
            remove_asset_if_present(repo, target, feed_file)


def protected_android_releases(repo, all_releases, series=ANDROID_SERIES):
    """Returns tags currently referenced by active online android-updater feed files."""
    target = next((r for r in all_releases if r["tag_name"] == "android-updater"), None)
    if target is None:
        return []
    files = assets(repo, target["id"])
    protected = []
    for feed_file, _, _, active in android_series_bounds(series):
        if not active or feed_file not in files:
            continue
        ver = download(repo, files[feed_file]).decode("utf-8", errors="replace").strip()
        if ver:
            tag = f"android-v{ver}"
            if tag not in protected:
                protected.append(tag)
    return protected


def withdraw(repo, all_releases, product, tag):
    release = next((r for r in all_releases if r["tag_name"] == tag), None)
    if release is None or parse_version_tag(product, tag) is None or release["draft"]:
        sys.exit(f"{tag} is not a published {product} release")
    if release["prerelease"]:
        if product == "desktop":
            files = assets(repo, release["id"])
            if desktop_state(repo, release, files) == "test":
                sys.exit(f"{tag} is a test release; only a final release is withdrawn")
        print(f"{tag} is already withdrawn")
        return
    api(f"repos/{repo}/releases/{release['id']}", "PATCH", {"prerelease": True})
    print(f"{tag} withdrawn")


def main(repo, product, *rest):
    if rest and rest[0] == "--latest-core-baseline":
        if product != "core" or len(rest) != 1:
            sys.exit(__doc__)
        baseline = latest_core_baseline(repo, releases(repo))
        if baseline:
            print(baseline)
        return
    if rest and rest[0] == "--check-series":
        if product != "android" or len(rest) != 3:
            sys.exit(__doc__)
        check_android_series(rest[1], rest[2])
        return
    if rest and rest[0] == "--protected-releases":
        if product != "android" or len(rest) != 1:
            sys.exit(__doc__)
        for tag in protected_android_releases(repo, releases(repo)):
            print(tag)
        return

    all_releases = releases(repo)
    if rest:
        if rest[0] != "--withdraw" or len(rest) != 2 or product not in APPS:
            sys.exit(__doc__)
        withdraw(repo, all_releases, product, rest[1])
        all_releases = releases(repo)
    if product == "core":
        sync_core(repo, all_releases)
    elif product == "desktop":
        sync_desktop(repo, all_releases)
    elif product == "android":
        sync_android(repo, all_releases)
    else:
        sys.exit(f"unknown product {product}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
