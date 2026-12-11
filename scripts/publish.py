"""Publishes the release of a tag from a prepared directory.

usage: publish.py <repo> <tag> <release dir> [--expected-manifest <verified-assets.sha256>]

The directory holds assets/, notes.md and release.json ({"title", "prerelease"}). The release is
built as a draft, which is not public: checksums.txt is added, every asset is uploaded and
checked against it, and only then is the draft published. A draft left by a failed run is
replaced, but only by a run of the same kind (test or not). A published release is never
changed; publishing its tag again only succeeds when the remote release is complete, has the
same prerelease state, and matches every local asset byte for byte.

For core-v* tags at or above DEBRAND_FIRST_VERSION:
- --expected-manifest <verified-assets.sha256> is mandatory (no duplicate filenames).
- MASKS environment variable is mandatory; the directory, title, and body are scanned with
  scan_public before any GitHub API call occurs.
- The local assets/ directory must contain the exact 14 required core assets matching the
  verified manifest byte for byte before any GitHub API call occurs.
- Only this manifest-verified entry appends CORE_GATE_MARKER to the published release body.

If APPROVED_APK_SHA256 is set in the environment, the single local .apk asset must match that
SHA-256 digest before any release mutation occurs.
"""

import argparse
import json
import os
import sys

from releases import (
    CORE_GATE_MARKER,
    CORE_SIGNED_TARGETS,
    DEBRAND_FIRST_VERSION,
    DESKTOP_REQUIRED_ASSETS,
    PRODUCT_TAG_RE,
    api,
    assets,
    complete,
    core_series_for,
    desktop_series_for,
    download,
    expected_core_assets,
    parse_checksums,
    parse_core_tag,
    parse_desktop_tag,
    releases,
    sha256,
    upload,
    validate_core_payload_zip,
    validate_desktop_update_json,
)
from scan_public import parse_masks, scan_memory_files, scan_text


def _ensure_gate_marker(notes):
    if CORE_GATE_MARKER in notes.splitlines():
        return notes
    base = notes.rstrip("\r\n")
    if not base:
        return f"{CORE_GATE_MARKER}\n"
    return f"{base}\n\n{CORE_GATE_MARKER}\n"


def _scan_public_release(tag, in_memory_files, title, body):
    masks = parse_masks(os.environ.get("MASKS", ""))
    if not masks:
        sys.exit(f"{tag}: MASKS environment variable is required before publishing")
    failed = scan_memory_files(in_memory_files, masks)
    if failed:
        sys.exit(f"{tag}: public content check failed in {len(failed)} file(s): {', '.join(failed)}")
    if scan_text(title, masks):
        sys.exit(f"{tag}: public content check failed in release title")
    if scan_text(body, masks):
        sys.exit(f"{tag}: public content check failed in release body")


def main(repo, tag, directory, expected_manifest=None):
    tag_match = PRODUCT_TAG_RE.fullmatch(tag or "")
    if not tag_match:
        sys.exit(f"{tag}: release tag must match (core|desktop|android)-v<major>.<minor>.<patch>")
    product = tag_match.group(1)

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
        full = os.path.join(asset_dir, name)
        if not os.path.isfile(full):
            sys.exit(f"{tag}: non-file entry in {asset_dir}: {name}")
        with open(full, "rb") as file:
            files[name] = file.read()
    if not files:
        sys.exit(f"{tag}: no assets to publish in {asset_dir}")

    local_digests = {name: sha256(data) for name, data in files.items()}

    core_info = parse_core_tag(tag)
    is_new_core = False
    if core_info is not None:
        version_str, version_tuple = core_info
        required = expected_core_assets(version_str)
        if set(files.keys()) != required:
            missing = sorted(required - set(files.keys()))
            extra = sorted(set(files.keys()) - required)
            sys.exit(f"{tag}: core asset set mismatch (14 required): missing={missing}, extra={extra}")
        if version_tuple >= DEBRAND_FIRST_VERSION:
            is_new_core = True
            series_id, _, active, _ = core_series_for(version_tuple)
            if not active:
                sys.exit(f"{tag}: core series {series_id} is retired")
            if not expected_manifest:
                sys.exit(
                    f"{tag}: --expected-manifest <verified-assets.sha256> is mandatory for core >= v{'.'.join(map(str, DEBRAND_FIRST_VERSION))}"
                )
            for base in CORE_SIGNED_TARGETS:
                zip_name = f"{base}-{version_str}.core.zip"
                ok, reason = validate_core_payload_zip(tag, zip_name, files[zip_name])
                if not ok:
                    sys.exit(reason)

    if expected_manifest:
        if not os.path.isfile(expected_manifest):
            sys.exit(f"{tag}: expected manifest does not exist: {expected_manifest}")
        with open(expected_manifest, "rb") as file:
            expected_digests = parse_checksums(file.read(), strict_unique=True)
        if not expected_digests:
            sys.exit(f"{tag}: expected manifest is empty, malformed, or has duplicate entries: {expected_manifest}")
        if set(expected_digests.keys()) != set(local_digests.keys()):
            missing = sorted(set(expected_digests.keys()) - set(local_digests.keys()))
            extra = sorted(set(local_digests.keys()) - set(expected_digests.keys()))
            sys.exit(f"{tag}: asset names do not match {expected_manifest}: missing={missing}, extra={extra}")
        mismatches = [
            f"{name} (expected {expected_digests[name]}, got {local_digests[name]})"
            for name in sorted(expected_digests)
            if local_digests[name] != expected_digests[name]
        ]
        if mismatches:
            sys.exit(f"{tag}: local asset digests do not match {expected_manifest}: " + "; ".join(mismatches))

    if product == "android":
        expected_apk = f"byway-android-{tag_match.group(2)}-arm64.apk"
        if expected_apk not in files:
            sys.exit(f"{tag}: android asset directory missing {expected_apk}")
    elif product == "desktop":
        for req in DESKTOP_REQUIRED_ASSETS:
            if req not in files:
                sys.exit(f"{tag}: desktop asset directory missing {req}")
        desktop_info = parse_desktop_tag(tag)
        if desktop_info is None:
            sys.exit(f"{tag}: invalid desktop release tag")
        _, ver_tuple = desktop_info
        series_id, active, _, _, _, _ = desktop_series_for(ver_tuple)
        if not active:
            sys.exit(f"{tag}: desktop series {series_id} is retired")
        ok, reason = validate_desktop_update_json(tag, files["update.json"])
        if not ok:
            sys.exit(reason)

    if is_new_core:
        notes = _ensure_gate_marker(notes)

    approved_apk_sha = os.environ.get("APPROVED_APK_SHA256", "").strip().lower()
    if approved_apk_sha:
        apks = [name for name in files if name.endswith(".apk")]
        if len(apks) != 1:
            sys.exit(f"{tag}: APPROVED_APK_SHA256 requires exactly one .apk asset, found {apks}")
        actual = sha256(files[apks[0]])
        if actual != approved_apk_sha:
            sys.exit(f"{tag}: {apks[0]} SHA-256 {actual} does not match APPROVED_APK_SHA256 {approved_apk_sha}")

    checksums = "".join(f"{digest}  {name}\n" for name, digest in local_digests.items())
    files["checksums.txt"] = checksums.encode()

    if is_new_core:
        _scan_public_release(tag, files, str(meta.get("title", "")), notes)

    for release in releases(repo):
        if release["tag_name"] != tag:
            continue
        if not release["draft"]:
            if bool(release.get("prerelease")) != bool(meta["prerelease"]):
                sys.exit(f"{tag} is already published with a different prerelease state (e.g. withdrawn); publish a new version instead")
            if not complete(repo, release):
                sys.exit(f"{tag} is published but incomplete; publish a new version instead")
            remote_files = assets(repo, release["id"])
            remote_digests = parse_checksums(
                download(repo, remote_files["checksums.txt"]),
                strict_unique=(core_info is not None),
            )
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
    if set(uploaded.keys()) != set(files.keys()):
        sys.exit(f"{tag}: draft asset set does not match expected files: {sorted(uploaded.keys())}")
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


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Publish a release from a prepared directory.")
    parser.add_argument("repo")
    parser.add_argument("tag")
    parser.add_argument("directory")
    parser.add_argument("--expected-manifest", default=None, help="Path to verified-assets.sha256")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args(sys.argv[1:])
    main(args.repo, args.tag, args.directory, expected_manifest=args.expected_manifest)
