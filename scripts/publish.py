"""Publishes the release of a tag from a prepared directory.

usage: publish.py <repo> <tag> <release dir>

The directory holds assets/, notes.md and release.json ({"title", "prerelease"}). The release is
built as a draft, which is not public: checksums.txt is added, every asset is uploaded and
checked against it, and only then is the draft published. A draft left by a failed run is
replaced, but only by a run of the same kind (test or not). A published release is never
changed; publishing its tag again only checks it.

A server is for the owner's own machines, not for anyone else: its release stays a draft,
which only the owner sees and downloads, and its tag is removed, so nothing of it is public.
Publishing the tag again rebuilds the draft.
"""

import json
import os
import re
import sys

from releases import api, assets, complete, releases, sha256, upload


def main(repo, tag, directory):
    meta_path = os.path.join(directory, "release.json")
    with open(meta_path, encoding="utf-8") as file:
        meta = json.load(file)
    with open(os.path.join(directory, "notes.md"), encoding="utf-8") as file:
        notes = file.read()
    asset_dir = os.path.join(directory, "assets")

    for release in releases(repo):
        if release["tag_name"] != tag:
            continue
        if not release["draft"]:
            if complete(repo, release):
                print(f"{tag} is already published")
                return
            sys.exit(f"{tag} is published but incomplete; publish a new version instead")
        if release["prerelease"] != bool(meta["prerelease"]):
            kind = "a test release" if release["prerelease"] else "a final release"
            sys.exit(f"{tag} has an unpublished draft of {kind}; rerun it the same way or delete the draft first")
        api(f"repos/{repo}/releases/{release['id']}", "DELETE")
        print(f"removed the unpublished draft of {tag}")

    files = {}
    for name in sorted(os.listdir(asset_dir)):
        if name == "checksums.txt":
            continue
        with open(os.path.join(asset_dir, name), "rb") as file:
            files[name] = file.read()
    checksums = "".join(f"{sha256(data)}  {name}\n" for name, data in files.items())
    files["checksums.txt"] = checksums.encode()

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
    if re.fullmatch(r"server-type[1-9][0-9]*-v.+", tag):
        api(f"repos/{repo}/git/refs/tags/{tag}", "DELETE")
        print(f"kept {tag} as a draft with {len(files)} files, and removed its tag")
        return
    api(f"repos/{repo}/releases/{draft['id']}", "PATCH", {"draft": False, "make_latest": "false"})
    published = api(f"repos/{repo}/releases/{draft['id']}")
    if not complete(repo, published):
        sys.exit(f"{tag} was published but does not check out against its checksums")
    print(f"published {tag} with {len(files)} files")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
