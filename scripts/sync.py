"""Points the fixed releases of a product at its newest eligible version, or withdraws one.

usage: sync.py <repo> <product> [--withdraw <tag>]
       sync.py <repo> core --latest-core-baseline
       sync.py <repo> desktop --protected-releases
       sync.py <repo> android --check-series <tag> <feed_file>
       sync.py <repo> android --protected-releases

Each fixed release follows from the version releases alone, never from what it currently
holds, so running this again repairs a channel left half-written, and runs that overlap end the
same. Only complete releases count (see releases.complete). A desktop release is a final
release, a test release (a pre-release whose update.json is marked fork.test) or a withdrawn
one (a pre-release without that mark), which no channel points at. An Android release is a
final release or a withdrawn one (a pre-release).

  core-latest      per-series version feed files (see releases.CORE_SERIES):
                   version.txt (s1), version-s2.txt (s2)
  desktop-updater  per-series feeds (see releases.DESKTOP_SERIES):
                   s1: update.json / version.txt / byway-desktop-install-linux.sh
                   s2: update-s2.json / version-s2.txt / byway-desktop-install-linux-s2.sh
                   When an active series had non-draft history but has no eligible release
                   left (e.g. its only release was withdrawn), an empty candidate manifest
                   ({"version": "0.0.0", "platforms": {}}) is written to feed_update so
                   clients invalidate cached updates, and feed_version/feed_linux_script
                   are removed.
  android-updater  per-series version feed files (see releases.ANDROID_SERIES): each active
                   series gets the newest complete final Android version in its half-open
                   interval, or has its feed file removed when none exists; retired series
                   always have their feed file removed.

Withdrawing marks a final desktop or Android release as a pre-release (idempotently if already
withdrawn), then syncs.
"""

import json
import re
import sys

from releases import (
    ANDROID_SERIES,
    CORE_SERIES,
    DEBRAND_FIRST_VERSION,
    DESKTOP_SERIES,
    api,
    assets,
    complete,
    core_series_bounds,
    desktop_series_bounds,
    digest,
    download,
    releases,
    sha256,
    upload,
)

VERSION = r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
INSTALLER = "byway-desktop-install-linux.sh"
EMPTY_DESKTOP_UPDATE = (json.dumps({"version": "0.0.0", "platforms": {}}, indent=2) + "\n").encode("utf-8")
CHANNELS = {
    "core-latest": ("core", "Newest version of byway-core."),
    "desktop-updater": ("desktop", "Update feed of byway-desktop."),
    "android-updater": ("android", "Update feed of byway-android."),
}
APPS = ("desktop", "android")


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
    """(version, release) of the published (non-draft) releases of a product, newest first."""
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
        raise RuntimeError(f"{release['tag_name']}/{name} did not read back as written")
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


def sync_core(repo, all_releases, series=CORE_SERIES):
    core_versions = versions(repo, all_releases, "core")
    target = next((r for r in all_releases if r["tag_name"] == "core-latest"), None)
    errors = []

    for series_id, feed_file, lower, upper, active, _ in core_series_bounds(series):
        try:
            if not active:
                remove_asset_if_present(repo, target, feed_file)
                continue

            chosen = None
            for version, release in core_versions:
                if version < lower or (upper is not None and version >= upper):
                    continue
                if release.get("prerelease"):
                    continue
                if complete(repo, release):
                    chosen = release
                    break
                print(f"{release['tag_name']} is incomplete, skipped")

            if chosen is not None:
                if target is None:
                    target = channel(repo, all_releases, "core-latest")
                text = chosen["tag_name"][len("core-"):] + "\n"
                write(repo, target, feed_file, text.encode())
                continue

            # Distinguish initial bootstrap (no existing channel file) from a broken/stale channel pointer.
            if target is not None:
                target_files = assets(repo, target["id"])
                if feed_file in target_files:
                    existing = download(repo, target_files[feed_file]).decode("utf-8", errors="replace").strip()
                    errors.append(
                        f"core-latest/{feed_file} currently points to {existing!r}, but no complete core release exists for {series_id}"
                    )
                    continue
            print(f"no complete core release for {series_id} ({feed_file})")
        except Exception as exc:
            errors.append(f"core series {series_id} ({feed_file}) sync failed: {exc}")

    if errors:
        sys.exit("; ".join(errors))


def sync_desktop(repo, all_releases, series=DESKTOP_SERIES):
    desktop_versions = versions(repo, all_releases, "desktop")
    target = next((r for r in all_releases if r["tag_name"] == "desktop-updater"), None)
    errors = []

    for (
        series_id,
        lower,
        upper,
        active,
        _,
        feed_update,
        feed_version,
        feed_linux_script,
    ) in desktop_series_bounds(series):
        try:
            if not active:
                remove_asset_if_present(repo, target, feed_update)
                remove_asset_if_present(repo, target, feed_version)
                remove_asset_if_present(repo, target, feed_linux_script)
                continue

            in_series = [
                (version, release)
                for version, release in desktop_versions
                if version >= lower and (upper is None or version < upper)
            ]
            has_history = bool(in_series)

            feed = final = None
            for _, release in in_series:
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
                if has_history:
                    if target is None:
                        target = channel(repo, all_releases, "desktop-updater")
                    write(repo, target, feed_update, EMPTY_DESKTOP_UPDATE)
                    remove_asset_if_present(repo, target, feed_version)
                    remove_asset_if_present(repo, target, feed_linux_script)
                    print(f"warning: desktop series {series_id} has no eligible release; wrote empty {feed_update}")
                else:
                    print(f"no desktop release yet for {series_id}")
                continue

            # Fetch all source assets before mutating the channel so a transient read error never half-writes.
            feed_update_bytes = download(repo, feed["update.json"])
            final_payload = None
            if final is not None:
                release, files = final
                final_payload = (
                    (release["tag_name"][len("desktop-v"):] + "\n").encode(),
                    download(repo, files[INSTALLER]),
                )

            if target is None:
                target = channel(repo, all_releases, "desktop-updater")
            write(repo, target, feed_update, feed_update_bytes)
            if final_payload is None:
                remove_asset_if_present(repo, target, feed_version)
                remove_asset_if_present(repo, target, feed_linux_script)
                print(
                    f"warning: desktop series {series_id} has no final release; removed {feed_version} and {feed_linux_script}"
                )
                continue

            version_bytes, installer_bytes = final_payload
            write(repo, target, feed_version, version_bytes)
            write(repo, target, feed_linux_script, installer_bytes)
        except Exception as exc:
            errors.append(f"desktop series {series_id} sync failed: {exc}")

    if errors:
        sys.exit("; ".join(errors))


def protected_desktop_releases(repo, all_releases, series=DESKTOP_SERIES):
    """For each active desktop series, protects:
    1) the release currently referenced by the live desktop-updater feed_update asset (if non-empty),
    2) latest complete final release,
    3) previous complete final release (rollback target if latest final is withdrawn).
    """
    desktop_versions = versions(repo, all_releases, "desktop")
    target = next((r for r in all_releases if r["tag_name"] == "desktop-updater"), None)
    channel_files = assets(repo, target["id"]) if target is not None else {}
    protected = []

    for series_id, lower, upper, active, _, feed_update, _, _ in desktop_series_bounds(series):
        if not active:
            continue
        series_tags = {
            release["tag_name"]
            for version, release in desktop_versions
            if version >= lower and (upper is None or version < upper)
        }
        staged = f"{feed_update}.next"
        has_live = feed_update in channel_files
        has_staged = staged in channel_files
        if not has_live and has_staged:
            sys.exit(
                f"desktop-updater/{feed_update} rename is incomplete (only {staged} exists) for {series_id}"
            )

        live_tags = []
        for asset_name in (feed_update, staged):
            if asset_name not in channel_files:
                continue
            try:
                doc = json.loads(download(repo, channel_files[asset_name]).decode("utf-8"))
            except Exception as exc:
                sys.exit(f"failed to read live desktop-updater/{asset_name} for {series_id}: {exc}")
            if not isinstance(doc, dict) or not isinstance(doc.get("version"), str):
                sys.exit(f"live desktop-updater/{asset_name} for {series_id} has invalid version field")
            ver = doc["version"].strip().lstrip("v")
            if not ver:
                sys.exit(f"live desktop-updater/{asset_name} for {series_id} has empty version")
            if ver == "0.0.0":
                platforms = doc.get("platforms")
                if platforms is not None and platforms != {}:
                    sys.exit(
                        f"live desktop-updater/{asset_name} for {series_id} has version 0.0.0 with non-empty platforms"
                    )
                continue
            candidate_tag = f"desktop-v{ver}"
            if candidate_tag not in series_tags:
                sys.exit(
                    f"live desktop-updater/{asset_name} for {series_id} references unknown or cross-series release {candidate_tag}"
                )
            if candidate_tag not in live_tags:
                live_tags.append(candidate_tag)

        finals = []
        for version, release in desktop_versions:
            if version < lower or (upper is not None and version >= upper):
                continue
            if not complete(repo, release):
                continue
            files = assets(repo, release["id"])
            state = desktop_state(repo, release, files)
            if state == "final":
                finals.append(release["tag_name"])
            if len(finals) >= 2:
                break

        for tag in live_tags + finals[:2]:
            if tag not in protected:
                protected.append(tag)
    return protected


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
            try:
                write(repo, target, feed_file, text.encode())
            except RuntimeError as exc:
                sys.exit(str(exc))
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
        if len(rest) != 1:
            sys.exit(__doc__)
        if product == "android":
            for tag in protected_android_releases(repo, releases(repo)):
                print(tag)
            return
        if product == "desktop":
            for tag in protected_desktop_releases(repo, releases(repo)):
                print(tag)
            return
        sys.exit(__doc__)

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
