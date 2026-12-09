"""Publishes the release of a tag from a prepared directory.

usage: publish.py <repo> <tag> <release dir>

The directory holds assets/, notes.md and release.json ({"title", "prerelease"}). The release is
built as a draft, which is not public: checksums.txt is added, every asset is uploaded and
checked against it, and only then is the draft published. A draft left by a failed run is
replaced, but only by a run of the same kind (test or not). A published release is never
changed; publishing its tag again only succeeds when the remote release is complete, has the
same prerelease state, and matches every local asset byte for byte.

If APPROVED_APK_SHA256 is set in the environment, the single local .apk asset must match that
SHA-256 digest before any release mutation occurs.
"""

import json
import os
import sys

from releases import api, assets, complete, download, parse_checksums, releases, sha256, upload


def main(repo, tag, directory):
    meta_path = os.path.join(directory, "release.json")
    with open(meta_path, encoding="utf-8") as file:
        meta = json.load(file)
    with open(os.path.join(directory, "notes.md"), encoding="utf-8") as file:
        notes = file.read()
    asset_dir = os.path.join(directory, "assets")

    files = {}
    for name in sorted(os.listdir(asset_dir)):
        if name == "checksums.txt":
            continue
        with open(os.path.join(asset_dir, name), "rb") as file:
            files[name] = file.read()
    if not files:
        sys.exit(f"{tag}: no assets to publish in {asset_dir}")

    approved_apk_sha = os.environ.get("APPROVED_APK_SHA256", "").strip().lower()
    if approved_apk_sha:
        apks = [name for name in files if name.endswith(".apk")]
        if len(apks) != 1:
            sys.exit(f"{tag}: APPROVED_APK_SHA256 requires exactly one .apk asset, found {apks}")
        actual = sha256(files[apks[0]])
        if actual != approved_apk_sha:
            sys.exit(f"{tag}: {apks[0]} SHA-256 {actual} does not match APPROVED_APK_SHA256 {approved_apk_sha}")

    local_digests = {name: sha256(data) for name, data in files.items()}
    checksums = "".join(f"{digest}  {name}\n" for name, digest in local_digests.items())
    files["checksums.txt"] = checksums.encode()

    for release in releases(repo):
        if release["tag_name"] != tag:
            continue
        if not release["draft"]:
            if bool(release.get("prerelease")) != bool(meta["prerelease"]):
                sys.exit(f"{tag} is already published with a different prerelease state (e.g. withdrawn); publish a new version instead")
            if not complete(repo, release):
                sys.exit(f"{tag} is published but incomplete; publish a new version instead")
            remote_files = assets(repo, release["id"])
            remote_digests = parse_checksums(download(repo, remote_files["checksums.txt"]))
            if remote_digests != local_digests:
                sys.exit(f"{tag} is already published with different assets; publish a new version instead")
            print(f"{tag} is already published")
            return
        if release["prerelease"] != bool(meta["prerelease"]):
            kind = "a test release" if release["prerelease"] else "a final release"
            sys.exit(f"{tag} has an unpublished draft of {kind}; rerun it the same way or delete the draft first")
        api(f"repos/{repo}/releases/{release['id']}", "DELETE")
        print(f"removed the unpublished draft of {tag}")

    draft = api(
        f"repos/{repo}/releases",
        "POST",
        {
            "tag_name": tag,
            "name": meta["title"],
            "body": notes,
            "draft": True,
            "prerelease": bool(meta["prerelease"]),
            "make_latest": "false",
        },
    )
    for name, data in files.items():
        upload(repo, draft["id"], name, data)
    uploaded = assets(repo, draft["id"])
    for name, data in files.items():
        asset = uploaded.get(name)
        if asset is None or asset.get("size") != len(data):
            sys.exit(f"{name} did not upload completely")
        value = asset.get("digest") or ""
        if value and value != f"sha256:{sha256(data)}":
            sys.exit(f"{name} does not match what was uploaded")
    api(f"repos/{repo}/releases/{draft['id']}", "PATCH", {"draft": False, "make_latest": "false"})
    published = api(f"repos/{repo}/releases/{draft['id']}")
    if not complete(repo, published):
        sys.exit(f"{tag} was published but does not check out against its checksums")
    print(f"published {tag} with {len(files)} files")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
