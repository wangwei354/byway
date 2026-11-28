"""Points the fixed releases of a product at its newest eligible version, or withdraws one.

usage: sync.py <repo> <product> [--withdraw <tag>]

Each fixed release follows from the version releases alone, never from what it currently
holds, so running this again repairs a channel left half-written, and runs that overlap end the
same. Only complete releases count (see releases.complete). A desktop release is a final
release, a test release (a pre-release whose update.json is marked fork.test) or a withdrawn
one (a pre-release without that mark), which no channel points at. An Android release is a
final release or a withdrawn one (a pre-release).

  core-latest      version.txt: the newest core version
  desktop-updater  update.json: that of the newest final or test desktop release
                   version.txt, byway-desktop-install-linux.sh: those of the newest final one
  android-updater  version.txt: the newest final Android version, without the v; removed when
                   there is none, as after withdrawing the only one

Withdrawing marks a final desktop or Android release as a pre-release, then syncs.
"""

import json
import re
import sys

from releases import api, assets, complete, download, digest, releases, sha256, upload

VERSION = r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
INSTALLER = "byway-desktop-install-linux.sh"
CHANNELS = {
    "core-latest": ("core", "Newest version of byway-core."),
    "desktop-updater": ("desktop", "Update feed of byway-desktop."),
    "android-updater": ("android", "Update feed of byway-android."),
}
APPS = ("desktop", "android")


def versions(repo, all_releases, product):
    """(version, release) of the published releases of a product, newest first."""
    found = []
    for release in all_releases:
        m = re.fullmatch(f"{product}-{VERSION}", release["tag_name"])
        if m and not release["draft"]:
            found.append((tuple(int(part) for part in m.groups()), release))
    return sorted(found, key=lambda item: item[0], reverse=True)


def channel(repo, all_releases, tag):
    for release in all_releases:
        if release["tag_name"] == tag:
            return release
    _, description = CHANNELS[tag]
    return api(
        f"repos/{repo}/releases",
        "POST",
        {"tag_name": tag, "name": tag, "body": description, "prerelease": True, "make_latest": "false"},
    )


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


def desktop_state(repo, release, files):
    if not release["prerelease"]:
        return "final"
    if "update.json" not in files:
        return "withdrawn"
    update = json.loads(download(repo, files["update.json"]))
    return "test" if update.get("fork", {}).get("test") else "withdrawn"


def sync_core(repo, all_releases):
    for version, release in versions(repo, all_releases, "core"):
        if complete(repo, release):
            text = release["tag_name"][len("core-"):] + "\n"
            write(repo, channel(repo, all_releases, "core-latest"), "version.txt", text.encode())
            return
        print(f"{release['tag_name']} is incomplete, skipped")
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


def sync_android(repo, all_releases):
    for version, release in versions(repo, all_releases, "android"):
        if release["prerelease"]:
            continue
        if not complete(repo, release):
            print(f"{release['tag_name']} is incomplete, skipped")
            continue
        text = release["tag_name"][len("android-v"):] + "\n"
        write(repo, channel(repo, all_releases, "android-updater"), "version.txt", text.encode())
        return
    print("no complete final Android release")
    target = next((r for r in all_releases if r["tag_name"] == "android-updater"), None)
    if target is not None:
        files = assets(repo, target["id"])
        for name in ("version.txt", "version.txt.next"):
            if name in files:
                api(f"repos/{repo}/releases/assets/{files[name]['id']}", "DELETE")
                print(f"android-updater/{name} removed")


def withdraw(repo, all_releases, product, tag):
    release = next((r for r in all_releases if r["tag_name"] == tag), None)
    if release is None or not re.fullmatch(f"{product}-{VERSION}", tag) or release["draft"]:
        sys.exit(f"{tag} is not a published {product} release")
    if release["prerelease"]:
        sys.exit(f"{tag} is a test or withdrawn release; only a final release is withdrawn")
    api(f"repos/{repo}/releases/{release['id']}", "PATCH", {"prerelease": True})
    print(f"{tag} withdrawn")


def main(repo, product, *rest):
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
    elif re.fullmatch(r"server-type[1-9][0-9]*", product):
        print(f"{product} has no fixed releases")
    else:
        sys.exit(f"unknown product {product}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
