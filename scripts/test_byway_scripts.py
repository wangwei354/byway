#!/usr/bin/env python3
"""Unit tests for releases.py, publish.py, sync.py, and core_gate.py."""
from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import core_gate
import plan
import publish
import releases
import sync

TEST_MASKS = "secretword\nforbidden-token\n"


class FakeGitHub:
    """In-memory mock for releases.py GitHub API primitives."""

    def __init__(self) -> None:
        self.next_id = 1
        self.releases: dict[int, dict] = {}
        self.assets: dict[int, dict[str, dict]] = {}
        self.blobs: dict[int, bytes] = {}
        self.calls: list[tuple] = []

    def add_release(self, tag: str, *, draft: bool = False, prerelease: bool = False, body: str = "", files: dict[str, bytes] | None = None) -> dict:
        rid = self.next_id
        self.next_id += 1
        rel = {"id": rid, "tag_name": tag, "draft": draft, "prerelease": prerelease, "body": body}
        self.releases[rid] = rel
        self.assets[rid] = {}
        for name, data in (files or {}).items():
            self.add_asset(rid, name, data)
        return rel

    def add_asset(self, rid: int, name: str, data: bytes) -> dict:
        aid = self.next_id
        self.next_id += 1
        asset = {"id": aid, "name": name, "size": len(data), "digest": f"sha256:{releases.sha256(data)}"}
        self.assets[rid][name] = asset
        self.blobs[aid] = data
        return asset

    def api(self, path: str, method: str = "GET", body=None):
        self.calls.append((method, path, body))
        if path.endswith("/releases") and method == "POST":
            return self.add_release(
                body["tag_name"],
                draft=bool(body.get("draft", False)),
                prerelease=bool(body.get("prerelease", False)),
                body=body.get("body", ""),
            )
        if "/releases/assets/" in path:
            aid = int(path.rsplit("/", 1)[1])
            for rid, amap in self.assets.items():
                for name, asset in list(amap.items()):
                    if asset["id"] == aid:
                        if method == "DELETE":
                            del amap[name]
                            self.blobs.pop(aid, None)
                            return None
                        if method == "PATCH":
                            new_name = body["name"]
                            del amap[name]
                            asset["name"] = new_name
                            amap[new_name] = asset
                            return asset
            raise AssertionError(f"asset {aid} not found")
        if "/releases/" in path:
            rid = int(path.rsplit("/", 1)[1])
            if method == "GET":
                return dict(self.releases[rid])
            if method == "DELETE":
                self.releases.pop(rid)
                self.assets.pop(rid, None)
                return None
            if method == "PATCH":
                self.releases[rid].update(body)
                return dict(self.releases[rid])
        raise AssertionError(f"unexpected api call: {method} {path}")

    def list_releases(self, repo: str):
        self.calls.append(("LIST_RELEASES", repo))
        return [dict(r) for r in self.releases.values()]

    def list_assets(self, repo: str, rid: int):
        return {name: dict(a) for name, a in self.assets.get(rid, {}).items()}

    def download(self, repo: str, asset: dict) -> bytes:
        return self.blobs[asset["id"]]

    def upload(self, repo: str, rid: int, name: str, data: bytes) -> dict:
        self.calls.append(("UPLOAD", rid, name))
        return self.add_asset(rid, name, data)


def make_android_files(ver: str, payload: bytes = b"apk-bytes") -> dict[str, bytes]:
    apk_name = f"byway-android-{ver}-arm64.apk"
    checksums = f"{releases.sha256(payload)}  {apk_name}\n".encode()
    return {apk_name: payload, "checksums.txt": checksums}


def canonical_core_asset_names(version: str) -> set[str]:
    """Independent specification of the 14 required core assets (excluding checksums.txt)."""
    return {
        f"byway-core-windows-amd64-v2-{version}.zip",
        f"byway-core-linux-amd64-v2-{version}.gz",
        f"byway-core-linux-arm64-{version}.gz",
        f"byway-core-darwin-arm64-{version}.gz",
        f"byway-core-darwin-amd64-v2-{version}.gz",
        f"byway-core-windows-amd64-v2-{version}.core.zip",
        f"byway-core-windows-amd64-v2-{version}.core.zip.sig",
        f"byway-core-linux-amd64-v2-{version}.core.zip",
        f"byway-core-linux-amd64-v2-{version}.core.zip.sig",
        f"byway-core-linux-arm64-{version}.core.zip",
        f"byway-core-linux-arm64-{version}.core.zip.sig",
        f"byway-core-darwin-arm64-{version}.core.zip",
        f"byway-core-darwin-arm64-{version}.core.zip.sig",
        "version.txt",
    }


def make_core_zip_bytes(version: str, fmt: int, seed: bytes = b"core") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("manifest.json", json.dumps({"format": fmt, "kind": "core", "version": version}))
        zf.writestr("payload.bin", seed)
    return buf.getvalue()


def make_core_files(version: str, seed: bytes = b"core", *, fmt: int | None = None) -> dict[str, bytes]:
    """Creates all 14 independently specified core assets plus checksums.txt."""
    if fmt is None:
        parsed = releases.parse_core_tag(f"core-{version}")
        if parsed is not None:
            _, _, _, fmt = releases.core_series_for(parsed[1])
        else:
            fmt = 1
    out = {}
    for name in sorted(canonical_core_asset_names(version)):
        if name == "version.txt":
            out[name] = f"{version}\n".encode()
        elif name.endswith(".core.zip"):
            out[name] = make_core_zip_bytes(version, fmt, seed + b":" + name.encode())
        else:
            out[name] = seed + b":" + name.encode()
    checksums = "".join(f"{releases.sha256(data)}  {name}\n" for name, data in sorted(out.items())).encode()
    out["checksums.txt"] = checksums
    return out


class TestReleasesComplete(unittest.TestCase):
    def test_expected_core_assets_matches_canonical_14_spec(self):
        self.assertEqual(
            releases.expected_core_assets("v26.1111.23"),
            canonical_core_asset_names("v26.1111.23"),
        )
        self.assertEqual(len(releases.expected_core_assets("v26.1111.23")), 14)

    def test_rejects_empty_checksums(self):
        gh = FakeGitHub()
        rel = gh.add_release("android-v26.1126.15", files={"checksums.txt": b""})
        with mock.patch.object(releases, "assets", gh.list_assets), mock.patch.object(releases, "download", gh.download):
            self.assertFalse(releases.complete("o/r", rel))

    def test_rejects_android_missing_expected_apk(self):
        gh = FakeGitHub()
        other = b"hello"
        files = {"other.txt": other, "checksums.txt": f"{releases.sha256(other)}  other.txt\n".encode()}
        rel = gh.add_release("android-v26.1126.15", files=files)
        with mock.patch.object(releases, "assets", gh.list_assets), mock.patch.object(releases, "download", gh.download):
            self.assertFalse(releases.complete("o/r", rel))

    def test_accepts_complete_android_release(self):
        gh = FakeGitHub()
        rel = gh.add_release("android-v26.1126.15", files=make_android_files("26.1126.15"))
        with mock.patch.object(releases, "assets", gh.list_assets), mock.patch.object(releases, "download", gh.download):
            self.assertTrue(releases.complete("o/r", rel))


class TestPublishGuards(unittest.TestCase):
    def _prep_dir(self, tmp: str, apk_bytes: bytes = b"candidate-apk", prerelease: bool = False) -> str:
        root = pathlib.Path(tmp)
        (root / "assets").mkdir()
        (root / "assets" / "byway-android-26.1126.15-arm64.apk").write_bytes(apk_bytes)
        (root / "notes.md").write_text("notes\n", encoding="utf-8")
        (root / "release.json").write_text(json.dumps({"title": "26.1126.15", "prerelease": prerelease}), encoding="utf-8")
        return str(root)

    def test_approved_apk_sha256_mismatch_blocks_before_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._prep_dir(tmp, b"wrong-apk")
            with (
                mock.patch.dict(os.environ, {"APPROVED_APK_SHA256": "0" * 64}),
                mock.patch.object(releases, "gh") as mock_gh,
            ):
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "android-v26.1126.15", d)
                mock_gh.assert_not_called()

    def test_desktop_rejects_non_file_entry_in_assets_before_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            assets_dir = root / "assets"
            assets_dir.mkdir()
            (assets_dir / "update.json").write_text("{}", encoding="utf-8")
            (assets_dir / "byway-desktop-installer.exe").mkdir()
            (root / "notes.md").write_text("notes\n", encoding="utf-8")
            (root / "release.json").write_text(json.dumps({"title": "desktop", "prerelease": False}), encoding="utf-8")
            with mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "desktop-v26.1103.8", str(root))
                mock_gh.assert_not_called()

    def test_refuses_withdrawn_same_tag_and_different_assets(self):
        gh = FakeGitHub()
        gh.add_release("android-v26.1126.15", prerelease=True, files=make_android_files("26.1126.15", b"candidate-apk"))
        with tempfile.TemporaryDirectory() as tmp:
            d = self._prep_dir(tmp, b"candidate-apk")
            with (
                mock.patch.object(publish, "releases", gh.list_releases),
                mock.patch.object(publish, "assets", gh.list_assets),
                mock.patch.object(publish, "download", gh.download),
                mock.patch.object(releases, "assets", gh.list_assets),
                mock.patch.object(releases, "download", gh.download),
            ):
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "android-v26.1126.15", d)

        gh2 = FakeGitHub()
        gh2.add_release("android-v26.1126.15", prerelease=False, files=make_android_files("26.1126.15", b"different-bytes"))
        with tempfile.TemporaryDirectory() as tmp:
            d = self._prep_dir(tmp, b"candidate-apk")
            with (
                mock.patch.object(publish, "releases", gh2.list_releases),
                mock.patch.object(publish, "assets", gh2.list_assets),
                mock.patch.object(publish, "download", gh2.download),
                mock.patch.object(releases, "assets", gh2.list_assets),
                mock.patch.object(releases, "download", gh2.download),
            ):
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "android-v26.1126.15", d)

    def test_publishes_new_release_with_approved_sha(self):
        gh = FakeGitHub()
        payload = b"approved-candidate-apk"
        with tempfile.TemporaryDirectory() as tmp:
            d = self._prep_dir(tmp, payload)
            with (
                mock.patch.dict(os.environ, {"APPROVED_APK_SHA256": releases.sha256(payload)}),
                mock.patch.object(publish, "releases", gh.list_releases),
                mock.patch.object(publish, "assets", gh.list_assets),
                mock.patch.object(publish, "download", gh.download),
                mock.patch.object(publish, "api", gh.api),
                mock.patch.object(publish, "upload", gh.upload),
                mock.patch.object(releases, "assets", gh.list_assets),
                mock.patch.object(releases, "download", gh.download),
            ):
                publish.main("o/r", "android-v26.1126.15", d)
                publish.main("o/r", "android-v26.1126.15", d)


class TestSyncAndroidSeries(unittest.TestCase):
    def test_check_series_boundaries(self):
        dual_active = (("version.txt", (0, 0, 0), True), ("version-s2.txt", (26, 1126, 15), True))
        sync.check_android_series("android-v26.1126.14", "version.txt", series=dual_active)
        sync.check_android_series("android-v26.1126.15", "version-s2.txt")
        with self.assertRaises(SystemExit):
            sync.check_android_series("android-v26.1126.14", "version-s2.txt")
        with self.assertRaises(SystemExit):
            sync.check_android_series("android-v26.1126.15", "version.txt")
        with self.assertRaises(SystemExit):
            sync.check_android_series("android-v26.1126.14", "version.txt")

    def test_dual_series_isolation_and_retirement(self):
        dual_active = (("version.txt", (0, 0, 0), True), ("version-s2.txt", (26, 1126, 15), True))
        gh = FakeGitHub()
        gh.add_release("android-v26.1126.14", files=make_android_files("26.1126.14", b"old-apk"))
        gh.add_release("android-v26.1126.15", files=make_android_files("26.1126.15", b"new-apk"))

        patches = (
            mock.patch.object(sync, "api", gh.api),
            mock.patch.object(sync, "assets", gh.list_assets),
            mock.patch.object(sync, "download", gh.download),
            mock.patch.object(sync, "upload", gh.upload),
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            all_rels = gh.list_releases("o/r")
            sync.sync_android("o/r", all_rels, series=dual_active)
            updater = next(r for r in gh.list_releases("o/r") if r["tag_name"] == "android-updater")
            ufiles = gh.list_assets("o/r", updater["id"])
            self.assertEqual(gh.download("o/r", ufiles["version.txt"]), b"26.1126.14\n")
            self.assertEqual(gh.download("o/r", ufiles["version-s2.txt"]), b"26.1126.15\n")
            self.assertEqual(
                sync.protected_android_releases("o/r", gh.list_releases("o/r"), series=dual_active),
                ["android-v26.1126.14", "android-v26.1126.15"],
            )

            sync.sync_android("o/r", gh.list_releases("o/r"))
            ufiles = gh.list_assets("o/r", updater["id"])
            self.assertNotIn("version.txt", ufiles)
            self.assertEqual(gh.download("o/r", ufiles["version-s2.txt"]), b"26.1126.15\n")
            self.assertEqual(
                sync.protected_android_releases("o/r", gh.list_releases("o/r")),
                ["android-v26.1126.15"],
            )

            sync.withdraw("o/r", gh.list_releases("o/r"), "android", "android-v26.1126.15")
            sync.withdraw("o/r", gh.list_releases("o/r"), "android", "android-v26.1126.15")
            sync.sync_android("o/r", gh.list_releases("o/r"))
            ufiles = gh.list_assets("o/r", updater["id"])
            self.assertNotIn("version.txt", ufiles)
            self.assertNotIn("version-s2.txt", ufiles)


class TestCoreReleaseGates(unittest.TestCase):
    def _prep_core_dir(
        self,
        tmp: str,
        version: str,
        *,
        notes_text: str | None = None,
        title: str | None = None,
        drop_asset: str | None = None,
        dup_manifest_line: str | None = None,
    ):
        root = pathlib.Path(tmp)
        assets_dir = root / "assets"
        assets_dir.mkdir()
        raw = make_core_files(version)
        raw.pop("checksums.txt")
        manifest_lines = []
        if dup_manifest_line:
            manifest_lines.append(dup_manifest_line)
        for name, data in sorted(raw.items()):
            manifest_lines.append(f"{releases.sha256(data)}  {name}\n")
            if name != drop_asset:
                (assets_dir / name).write_bytes(data)
        manifest_path = root / "verified-assets.sha256"
        manifest_path.write_text("".join(manifest_lines), encoding="utf-8")
        (root / "notes.md").write_text(
            notes_text if notes_text is not None else f"byway-core {version}\n",
            encoding="utf-8",
        )
        (root / "release.json").write_text(
            json.dumps({"title": title if title is not None else f"byway-core {version}", "prerelease": False}),
            encoding="utf-8",
        )
        return str(root), str(manifest_path)

    def test_complete_enforces_exact_14_assets_and_rejects_extra_remote_asset_and_malformed_tag(self):
        gh = FakeGitHub()
        # Legacy version (< DEBRAND_FIRST_VERSION): exact 14 assets + checksums.txt without marker is complete
        legacy = gh.add_release("core-v26.1111.23", body="byway-core v26.1111.23", files=make_core_files("v26.1111.23"))
        # New version (>= DEBRAND_FIRST_VERSION) without marker (e.g. old publish path): rejected
        unmarked = gh.add_release("core-v26.1111.24", body="byway-core v26.1111.24", files=make_core_files("v26.1111.24"))
        # New version missing 1 .sig asset: rejected
        partial_files = make_core_files("v26.1111.25")
        partial_files.pop("byway-core-linux-arm64-v26.1111.25.core.zip.sig")
        partial_files["checksums.txt"] = "".join(
            f"{releases.sha256(v)}  {k}\n" for k, v in sorted(partial_files.items()) if k != "checksums.txt"
        ).encode()
        partial = gh.add_release(
            "core-v26.1111.25",
            body=f"byway-core v26.1111.25\n\n{releases.CORE_GATE_MARKER}\n",
            files=partial_files,
        )
        # Valid lower debranded version
        good = gh.add_release(
            "core-v26.1111.26",
            body=f"byway-core v26.1111.26\n\n{releases.CORE_GATE_MARKER}\n",
            files=make_core_files("v26.1111.26"),
        )
        # Higher version with an unexpected 16th remote file (extra.txt): must be rejected!
        extra_files = make_core_files("v26.1111.27")
        extra_files["extra.txt"] = b"unexpected"
        with_extra = gh.add_release(
            "core-v26.1111.27",
            body=f"byway-core v26.1111.27\n\n{releases.CORE_GATE_MARKER}\n",
            files=extra_files,
        )
        # Malformed core tag (leading zero): rejected
        malformed = gh.add_release(
            "core-v26.1111.028",
            body=f"byway-core v26.1111.028\n\n{releases.CORE_GATE_MARKER}\n",
            files=make_core_files("v26.1111.028"),
        )
        patches = (
            mock.patch.object(sync, "api", gh.api),
            mock.patch.object(sync, "assets", gh.list_assets),
            mock.patch.object(sync, "download", gh.download),
            mock.patch.object(sync, "upload", gh.upload),
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            self.assertTrue(releases.complete("o/r", legacy))
            self.assertFalse(releases.complete("o/r", unmarked))
            self.assertFalse(releases.complete("o/r", partial))
            self.assertTrue(releases.complete("o/r", good))
            self.assertFalse(releases.complete("o/r", with_extra))
            self.assertFalse(releases.complete("o/r", malformed))
            # Baseline & channel sync must skip .27 (extra file) and pick .26
            self.assertEqual(sync.latest_core_baseline("o/r", gh.list_releases("o/r")), "core-v26.1111.26")
            sync.sync_core("o/r", gh.list_releases("o/r"))
            ch = next(r for r in gh.list_releases("o/r") if r["tag_name"] == "core-latest")
            ch_files = gh.list_assets("o/r", ch["id"])
            self.assertEqual(gh.download("o/r", ch_files["version.txt"]), b"v26.1111.23\n")
            self.assertEqual(gh.download("o/r", ch_files["version-s2.txt"]), b"v26.1111.26\n")

        # Idempotent publish re-run against .27 (which has 16th extra remote asset) must also fail
        with tempfile.TemporaryDirectory() as tmp:
            d, manifest = self._prep_core_dir(tmp, "v26.1111.27")
            with (
                mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}),
                mock.patch.object(publish, "releases", gh.list_releases),
                mock.patch.object(publish, "assets", gh.list_assets),
                mock.patch.object(publish, "download", gh.download),
                mock.patch.object(releases, "assets", gh.list_assets),
                mock.patch.object(releases, "download", gh.download),
            ):
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "core-v26.1111.27", d, expected_manifest=manifest)

    def test_publish_core_pre_api_guards_zero_gh_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, manifest = self._prep_core_dir(tmp, "v26.1111.24")
            with mock.patch.object(releases, "gh") as mock_gh:
                # 1. Malformed core tag (leading zero) & bare version tag & wrong-product tag -> zero API calls
                with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}):
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "core-v26.1111.024", d)
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "v26.1111.24", d, expected_manifest=manifest)
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "desktop-v26.1111.24", d)
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "android-v26.1111.24", d)
                # 2. Old 3-arg call without --expected-manifest -> zero API calls
                with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}):
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "core-v26.1111.24", d)
                # 3. Missing MASKS env var -> zero API calls
                with mock.patch.dict(os.environ, {"MASKS": ""}):
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "core-v26.1111.24", d, expected_manifest=manifest)
                # 4. Same-length 1-byte tamper on 1 plain package -> zero API calls
                tampered = pathlib.Path(d) / "assets" / "byway-core-linux-amd64-v2-v26.1111.24.gz"
                orig = tampered.read_bytes()
                flipped = bytes([orig[0] ^ 0xFF]) + orig[1:]
                self.assertEqual(len(flipped), len(orig))
                tampered.write_bytes(flipped)
                with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}):
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "core-v26.1111.24", d, expected_manifest=manifest)
                tampered.write_bytes(orig)
                # 5. Generated checksums.txt itself is scanned against MASKS
                with mock.patch.dict(os.environ, {"MASKS": "checksums.txt\n"}):
                    with self.assertRaises(SystemExit):
                        publish.main("o/r", "core-v26.1111.24", d, expected_manifest=manifest)
                mock_gh.assert_not_called()

        # 5. Masked string in notes.md or release.json title -> zero API calls even when manifest matches
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            d1, m1 = self._prep_core_dir(tmp1, "v26.1111.24", notes_text="byway-core v26.1111.24 secretword\n")
            d2, m2 = self._prep_core_dir(tmp2, "v26.1111.24", title="byway-core forbidden-token")
            with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}), mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "core-v26.1111.24", d1, expected_manifest=m1)
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "core-v26.1111.24", d2, expected_manifest=m2)
                mock_gh.assert_not_called()

        # 6. Duplicate filename in verified-assets.sha256 & missing 1 asset -> zero API calls
        with tempfile.TemporaryDirectory() as tmp3, tempfile.TemporaryDirectory() as tmp4:
            d3, m3 = self._prep_core_dir(tmp3, "v26.1111.24", dup_manifest_line=f"{'0'*64}  version.txt\n")
            d4, m4 = self._prep_core_dir(tmp4, "v26.1111.24", drop_asset="byway-core-darwin-amd64-v2-v26.1111.24.gz")
            with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}), mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "core-v26.1111.24", d3, expected_manifest=m3)
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "core-v26.1111.24", d4, expected_manifest=m4)
                mock_gh.assert_not_called()

    def test_publish_core_appends_gate_marker_and_is_idempotent(self):
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            # notes.md intentionally omits CORE_GATE_MARKER; publish.py adds it after all gates pass
            d, manifest = self._prep_core_dir(tmp, "v26.1111.24", notes_text="byway-core v26.1111.24\n")
            with (
                mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}),
                mock.patch.object(publish, "releases", gh.list_releases),
                mock.patch.object(publish, "assets", gh.list_assets),
                mock.patch.object(publish, "download", gh.download),
                mock.patch.object(publish, "api", gh.api),
                mock.patch.object(publish, "upload", gh.upload),
                mock.patch.object(releases, "assets", gh.list_assets),
                mock.patch.object(releases, "download", gh.download),
            ):
                publish.main("o/r", "core-v26.1111.24", d, expected_manifest=manifest)
                rel = next(r for r in gh.list_releases("o/r") if r["tag_name"] == "core-v26.1111.24")
                self.assertIn(releases.CORE_GATE_MARKER, rel["body"].splitlines())
                # Idempotent re-run succeeds
                publish.main("o/r", "core-v26.1111.24", d, expected_manifest=manifest)

    def test_sync_core_stale_empty_error_and_fresh_bootstrap(self):
        gh_stale = FakeGitHub()
        gh_stale.add_release("core-latest", prerelease=True, files={"version.txt": b"v26.1111.23\n"})
        gh_stale.add_release("core-v26.1111.24", body="no marker", files=make_core_files("v26.1111.24"))
        with (
            mock.patch.object(sync, "assets", gh_stale.list_assets),
            mock.patch.object(sync, "download", gh_stale.download),
            mock.patch.object(releases, "assets", gh_stale.list_assets),
            mock.patch.object(releases, "download", gh_stale.download),
        ):
            with self.assertRaises(SystemExit):
                sync.sync_core("o/r", gh_stale.list_releases("o/r"))

        gh_fresh = FakeGitHub()
        with (
            mock.patch.object(sync, "assets", gh_fresh.list_assets),
            mock.patch.object(sync, "download", gh_fresh.download),
            mock.patch.object(releases, "assets", gh_fresh.list_assets),
            mock.patch.object(releases, "download", gh_fresh.download),
        ):
            sync.sync_core("o/r", gh_fresh.list_releases("o/r"))


class TestCoreSensitivityGate(unittest.TestCase):
    def _init_git_repo(self, repo_dir: pathlib.Path) -> None:
        env = os.environ.copy()
        env.update(
            {
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        run = lambda *args: subprocess.run(["git", "-C", str(repo_dir), *args], env=env, check=True, capture_output=True)
        run("init", "-q")
        (repo_dir / "ci").mkdir()
        (repo_dir / "ci" / "build.sh").write_text("echo v1\n", encoding="utf-8")
        (repo_dir / "main.go").write_text("package main\n", encoding="utf-8")
        run("add", ".")
        run("commit", "-q", "-m", "v24")
        run("tag", "core-v26.1111.24")

        # v25: only business code changed (ci/ untouched)
        (repo_dir / "main.go").write_text("package main\n// biz change\n", encoding="utf-8")
        run("add", "main.go")
        run("commit", "-q", "-m", "v25")
        run("tag", "core-v26.1111.25")

        # v26: ci/ changed
        (repo_dir / "ci" / "build.sh").write_text("echo v2\n", encoding="utf-8")
        run("add", "ci/build.sh")
        run("commit", "-q", "-m", "v26")
        run("tag", "core-v26.1111.26")

    def test_core_gate_all_branches(self):
        gh = FakeGitHub()
        # 1. No baseline yet -> fail closed (must mention sync.yml)
        with (
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
        ):
            with self.assertRaises(SystemExit) as cm:
                core_gate.run_core_gate("o/r", "core-v26.1111.24", "/unused", all_releases_fn=gh.list_releases)
            self.assertIn("sync.yml", str(cm.exception))

        # Add complete baseline .24
        gh.add_release(
            "core-v26.1111.24",
            body=f"byway-core v26.1111.24\n\n{releases.CORE_GATE_MARKER}\n",
            files=make_core_files("v26.1111.24"),
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
        ):
            repo_dir = pathlib.Path(tmp) / "src"
            repo_dir.mkdir()
            self._init_git_repo(repo_dir)

            # 2. Same tag as baseline -> fail closed
            with self.assertRaises(SystemExit):
                core_gate.run_core_gate(
                    "o/r", "core-v26.1111.24", str(repo_dir),
                    all_releases_fn=gh.list_releases,
                    fetch_fn=lambda d, p, c: 0,
                )

            # 3. Fetch failure -> fail closed
            with self.assertRaises(SystemExit):
                core_gate.run_core_gate(
                    "o/r", "core-v26.1111.25", str(repo_dir),
                    all_releases_fn=gh.list_releases,
                    fetch_fn=lambda d, p, c: 1,
                )

            # 4. Non-ci/ change (.24 -> .25) -> PASS!
            prev = core_gate.run_core_gate(
                "o/r", "core-v26.1111.25", str(repo_dir),
                all_releases_fn=gh.list_releases,
                fetch_fn=lambda d, p, c: 0,
            )
            self.assertEqual(prev, "core-v26.1111.24")

            # 5. ci/ changed (.24 -> .26) -> fail closed with sync.yml hint
            with self.assertRaises(SystemExit) as cm:
                core_gate.run_core_gate(
                    "o/r", "core-v26.1111.26", str(repo_dir),
                    all_releases_fn=gh.list_releases,
                    fetch_fn=lambda d, p, c: 0,
                )
            self.assertIn("sync.yml", str(cm.exception))

            # 6. git diff error (non-existent candidate tag) -> fail closed
            with self.assertRaises(SystemExit):
                core_gate.run_core_gate(
                    "o/r", "core-v26.1111.99", str(repo_dir),
                    all_releases_fn=gh.list_releases,
                    fetch_fn=lambda d, p, c: 0,
                )

    def test_latest_core_baseline_ignores_legacy_and_unmarked_new(self):
        gh = FakeGitHub()
        # Only legacy complete .23 + unmarked new .24 exist -> baseline MUST be None and gate fails before fetch
        gh.add_release("core-v26.1111.23", body="byway-core v26.1111.23", files=make_core_files("v26.1111.23"))
        gh.add_release("core-v26.1111.24", body="byway-core v26.1111.24", files=make_core_files("v26.1111.24"))
        fetch_called = []
        with (
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
        ):
            self.assertIsNone(sync.latest_core_baseline("o/r", gh.list_releases("o/r")))
            with self.assertRaises(SystemExit):
                core_gate.run_core_gate(
                    "o/r", "core-v26.1111.25", "/unused",
                    all_releases_fn=gh.list_releases,
                    fetch_fn=lambda d, p, c: fetch_called.append((d, p, c)) or 0,
                )
            self.assertEqual(fetch_called, [])

            # Once a valid debranded release .25 is published, it becomes the baseline
            gh.add_release(
                "core-v26.1111.25",
                body=f"byway-core v26.1111.25\n\n{releases.CORE_GATE_MARKER}\n",
                files=make_core_files("v26.1111.25"),
            )
            self.assertEqual(sync.latest_core_baseline("o/r", gh.list_releases("o/r")), "core-v26.1111.25")

    def test_core_gate_default_fetch_adapter_direction(self):
        gh = FakeGitHub()
        gh.add_release(
            "core-v26.1111.24",
            body=f"byway-core v26.1111.24\n\n{releases.CORE_GATE_MARKER}\n",
            files=make_core_files("v26.1111.24"),
        )
        seen_calls = []

        def fake_run(cmd, env=None, check=False):
            seen_calls.append((cmd, dict(env) if env else None))
            return mock.Mock(returncode=0)

        with (
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
            mock.patch.object(core_gate.subprocess, "run", side_effect=fake_run),
        ):
            prev = core_gate.run_core_gate(
                "o/r", "core-v26.1111.25", "/tmp/core-src",
                all_releases_fn=gh.list_releases,
            )
        self.assertEqual(prev, "core-v26.1111.24")
        self.assertEqual(len(seen_calls), 2)
        fetch_cmd, fetch_env = seen_calls[0]
        self.assertEqual(fetch_cmd, ["bash", "scripts/fetch_source.sh", "/tmp/core-src"])
        self.assertEqual(fetch_env["RELEASE_TAG"], "core-v26.1111.25")
        self.assertEqual(fetch_env["ALSO_TAG"], "core-v26.1111.24")
        diff_cmd, _ = seen_calls[1]
        self.assertEqual(
            diff_cmd,
            ["git", "-C", "/tmp/core-src", "diff", "--quiet", "refs/tags/core-v26.1111.24..refs/tags/core-v26.1111.25", "--", "ci/"],
        )

    def test_publish_scans_exact_in_memory_bytes_for_masked_sig(self):
        import base64
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            assets_dir = root / "assets"
            assets_dir.mkdir()
            raw = make_core_files("v26.1111.24")
            raw.pop("checksums.txt")
            # Put a base64-encoded masked token inside a .sig asset and match its hash in manifest
            bad_sig = base64.b64encode(b"untrusted comment: contains secretword\n").decode() + "\n"
            raw["byway-core-linux-arm64-v26.1111.24.core.zip.sig"] = bad_sig.encode()
            manifest_lines = []
            for name, data in sorted(raw.items()):
                (assets_dir / name).write_bytes(data)
                manifest_lines.append(f"{releases.sha256(data)}  {name}\n")
            manifest = root / "verified-assets.sha256"
            manifest.write_text("".join(manifest_lines), encoding="utf-8")
            (root / "notes.md").write_text("byway-core v26.1111.24\n", encoding="utf-8")
            (root / "release.json").write_text(json.dumps({"title": "byway-core v26.1111.24", "prerelease": False}), encoding="utf-8")

            with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}), mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "core-v26.1111.24", str(root), expected_manifest=str(manifest))
                mock_gh.assert_not_called()


# Both desktop series active, as before s1 was retired.
DUAL_ACTIVE_DESKTOP = (
    ("s1", (0, 0, 0), True, 1, "update.json", "version.txt", "byway-desktop-install-linux.sh"),
    releases.DESKTOP_SERIES[1],
)


def dual_active_desktop_series_for(version):
    return releases.desktop_series_for(version, DUAL_ACTIVE_DESKTOP)


class TestStage2SeriesPipeline(unittest.TestCase):
    @staticmethod
    def _make_desktop_files(ver: str, fmt: int, *, test: bool = False) -> dict[str, bytes]:
        update_doc = {
            "version": ver,
            "platforms": {},
            "fork": {"format": fmt, **({"test": True} if test else {})},
        }
        update_bytes = json.dumps(update_doc).encode("utf-8")
        installer_bytes = f"#!/bin/sh\n# installer {ver}\n".encode("utf-8")
        checksums = (
            f"{releases.sha256(update_bytes)}  update.json\n"
            f"{releases.sha256(installer_bytes)}  byway-desktop-install-linux.sh\n"
        ).encode("utf-8")
        return {
            "update.json": update_bytes,
            "byway-desktop-install-linux.sh": installer_bytes,
            "checksums.txt": checksums,
        }

    def test_plan_selects_series_core_feed_and_rejects_mismatch(self):
        feeds = {"version.txt": "v26.1111.24", "version-s2.txt": "v26.1111.25"}
        with self.assertRaises(SystemExit) as cm:
            plan.plan_release("desktop-v26.1103.10", "o/r", "false", fetch_fn=lambda _r, f: feeds[f])
        self.assertIn("retired", str(cm.exception))
        with mock.patch.object(plan, "DESKTOP_SERIES", DUAL_ACTIVE_DESKTOP):
            p_s1 = plan.plan_release("desktop-v26.1103.10", "o/r", "false", fetch_fn=lambda _r, f: feeds[f])
        self.assertEqual(p_s1["series"], "s1")
        self.assertEqual(p_s1["payload_format"], "1")
        self.assertEqual(p_s1["core_version"], "v26.1111.24")

        p_s2 = plan.plan_release("desktop-v26.1103.11", "o/r", "false", fetch_fn=lambda _r, f: feeds[f])
        self.assertEqual(p_s2["series"], "s2")
        self.assertEqual(p_s2["payload_format"], "2")
        self.assertEqual(p_s2["core_version"], "v26.1111.25")

        p_android = plan.plan_release("android-v26.1126.15", "o/r", "false", fetch_fn=lambda _r, f: feeds[f])
        self.assertEqual(p_android["core_version"], "v26.1111.25")

        # Mismatched core feed version for s2 desktop fails immediately
        with self.assertRaises(SystemExit):
            plan.plan_release("desktop-v26.1103.11", "o/r", "false", fetch_fn=lambda _r, _f: "v26.1111.24")

    def test_publish_desktop_enforces_series_payload_format_before_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            assets_dir = root / "assets"
            assets_dir.mkdir()
            (root / "notes.md").write_text("desktop\n", encoding="utf-8")
            (root / "release.json").write_text(json.dumps({"title": "desktop", "prerelease": False}), encoding="utf-8")
            # s2 tag with format 1 update.json must be rejected with zero GitHub calls
            (assets_dir / "byway-desktop-install-linux.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (assets_dir / "update.json").write_text(json.dumps({"version": "26.1103.11", "fork": {"format": 1}}), encoding="utf-8")
            with mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit) as cm:
                    publish.main("o/r", "desktop-v26.1103.11", str(root))
                self.assertIn("fork.format", str(cm.exception))
                mock_gh.assert_not_called()

            # A tag of the retired s1 series is rejected with zero GitHub calls
            (assets_dir / "update.json").write_text(
                json.dumps({"version": "26.1103.10", "fork": {"format": 1}}), encoding="utf-8"
            )
            with mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit) as cm:
                    publish.main("o/r", "desktop-v26.1103.10", str(root))
                self.assertIn("retired", str(cm.exception))
                mock_gh.assert_not_called()

            # s1 tag with format 2 update.json, bool, or float must also be rejected with zero GitHub calls
            for bad_fmt in (2, True, 1.0):
                (assets_dir / "update.json").write_text(
                    json.dumps({"version": "26.1103.10", "fork": {"format": bad_fmt}}), encoding="utf-8"
                )
                with (
                    mock.patch.object(releases, "gh") as mock_gh,
                    mock.patch.object(publish, "desktop_series_for", dual_active_desktop_series_for),
                ):
                    with self.assertRaises(SystemExit) as cm:
                        publish.main("o/r", "desktop-v26.1103.10", str(root))
                    self.assertIn("fork.format", str(cm.exception))
                    mock_gh.assert_not_called()

            # Missing fixed Linux installer script must be rejected pre-API
            (assets_dir / "byway-desktop-install-linux.sh").unlink()
            (assets_dir / "update.json").write_text(json.dumps({"version": "26.1103.11", "fork": {"format": 2}}), encoding="utf-8")
            with mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit) as cm:
                    publish.main("o/r", "desktop-v26.1103.11", str(root))
                self.assertIn("byway-desktop-install-linux.sh", str(cm.exception))
                mock_gh.assert_not_called()

    def test_core_s2_rejects_format_1_zip_in_publish_and_complete(self):
        gh = FakeGitHub()
        bad_files = make_core_files("v26.1111.25", fmt=1)
        rel = gh.add_release("core-v26.1111.25", body=releases.CORE_GATE_MARKER, files=bad_files)
        with mock.patch.object(releases, "assets", gh.list_assets), mock.patch.object(releases, "download", gh.download):
            self.assertFalse(releases.complete("o/r", rel))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            assets_dir = root / "assets"
            assets_dir.mkdir()
            raw = dict(bad_files)
            raw.pop("checksums.txt")
            lines = []
            for name, data in sorted(raw.items()):
                (assets_dir / name).write_bytes(data)
                lines.append(f"{releases.sha256(data)}  {name}\n")
            manifest = root / "verified-assets.sha256"
            manifest.write_text("".join(lines), encoding="utf-8")
            (root / "notes.md").write_text("byway-core v26.1111.25\n", encoding="utf-8")
            (root / "release.json").write_text(json.dumps({"title": "byway-core v26.1111.25", "prerelease": False}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"MASKS": TEST_MASKS}), mock.patch.object(releases, "gh") as mock_gh:
                with self.assertRaises(SystemExit) as cm:
                    publish.main("o/r", "core-v26.1111.25", str(root), expected_manifest=str(manifest))
                self.assertIn("manifest.format", str(cm.exception))
                mock_gh.assert_not_called()

    def test_protected_desktop_keeps_live_test_release_before_resync(self):
        gh = FakeGitHub()
        gh.add_release("desktop-v26.1103.11", files=self._make_desktop_files("26.1103.11", 2))
        gh.add_release("desktop-v26.1103.12", files=self._make_desktop_files("26.1103.12", 2))
        gh.add_release("desktop-v26.1103.13", prerelease=True, files=self._make_desktop_files("26.1103.13", 2, test=True))
        with (
            mock.patch.object(sync, "api", gh.api),
            mock.patch.object(sync, "assets", gh.list_assets),
            mock.patch.object(sync, "download", gh.download),
            mock.patch.object(sync, "upload", gh.upload),
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", gh.download),
        ):
            sync.sync_desktop("o/r", gh.list_releases("o/r"))
            # Publish newer test release .14 without syncing yet: live feed still points to .13
            gh.add_release("desktop-v26.1103.14", prerelease=True, files=self._make_desktop_files("26.1103.14", 2, test=True))
            protected = sync.protected_desktop_releases("o/r", gh.list_releases("o/r"))
            self.assertEqual(protected, ["desktop-v26.1103.13", "desktop-v26.1103.12", "desktop-v26.1103.11"])

    def test_series_fault_isolation_allows_healthy_s2_to_sync(self):
        # Desktop: s1 download raises 503 -> s2 still syncs, overall exits non-zero
        gh = FakeGitHub()
        r_s1 = gh.add_release("desktop-v26.1103.10", files=self._make_desktop_files("26.1103.10", 1))
        gh.add_release("desktop-v26.1103.11", files=self._make_desktop_files("26.1103.11", 2))
        s1_update_id = gh.assets[r_s1["id"]]["update.json"]["id"]

        def flaky_download(repo, asset):
            if asset["id"] == s1_update_id:
                raise RuntimeError("HTTP 503 on s1 asset")
            return gh.download(repo, asset)

        with (
            mock.patch.object(sync, "api", gh.api),
            mock.patch.object(sync, "assets", gh.list_assets),
            mock.patch.object(sync, "download", flaky_download),
            mock.patch.object(sync, "upload", gh.upload),
            mock.patch.object(releases, "assets", gh.list_assets),
            mock.patch.object(releases, "download", flaky_download),
        ):
            with self.assertRaises(SystemExit):
                sync.sync_desktop("o/r", gh.list_releases("o/r"), series=DUAL_ACTIVE_DESKTOP)
        ch = next(r for r in gh.list_releases("o/r") if r["tag_name"] == "desktop-updater")
        ch_files = gh.list_assets("o/r", ch["id"])
        self.assertIn("update-s2.json", ch_files)
        self.assertEqual(gh.download("o/r", ch_files["version-s2.txt"]), b"26.1103.11\n")
        self.assertNotIn("update.json", ch_files)

        # Core: stale s1 pointer with no valid s1 release -> healthy s2 still writes version-s2.txt, overall exits non-zero
        gh_core = FakeGitHub()
        gh_core.add_release("core-latest", prerelease=True, files={"version.txt": b"v26.1111.24\n"})
        gh_core.add_release("core-v26.1111.25", body=releases.CORE_GATE_MARKER, files=make_core_files("v26.1111.25", fmt=2))
        with (
            mock.patch.object(sync, "api", gh_core.api),
            mock.patch.object(sync, "assets", gh_core.list_assets),
            mock.patch.object(sync, "download", gh_core.download),
            mock.patch.object(sync, "upload", gh_core.upload),
            mock.patch.object(releases, "assets", gh_core.list_assets),
            mock.patch.object(releases, "download", gh_core.download),
        ):
            with self.assertRaises(SystemExit):
                sync.sync_core("o/r", gh_core.list_releases("o/r"))
        ch_c = next(r for r in gh_core.list_releases("o/r") if r["tag_name"] == "core-latest")
        ch_c_files = gh_core.list_assets("o/r", ch_c["id"])
        self.assertEqual(gh_core.download("o/r", ch_c_files["version-s2.txt"]), b"v26.1111.25\n")

    def test_desktop_dual_series_sync_withdrawal_empty_sentinel_and_protection(self):
        gh = FakeGitHub()
        # 1. Two s1 finals exist; s2 has never published yet
        gh.add_release("desktop-v26.1103.9", files=self._make_desktop_files("26.1103.9", 1))
        gh.add_release("desktop-v26.1103.10", files=self._make_desktop_files("26.1103.10", 1))

        def run_sync(series=DUAL_ACTIVE_DESKTOP):
            with (
                mock.patch.object(sync, "api", gh.api),
                mock.patch.object(sync, "assets", gh.list_assets),
                mock.patch.object(sync, "download", gh.download),
                mock.patch.object(sync, "upload", gh.upload),
                mock.patch.object(releases, "assets", gh.list_assets),
                mock.patch.object(releases, "download", gh.download),
            ):
                sync.sync_desktop("o/r", gh.list_releases("o/r"), series=series)

        def get_protected(series=DUAL_ACTIVE_DESKTOP):
            with (
                mock.patch.object(sync, "assets", gh.list_assets),
                mock.patch.object(sync, "download", gh.download),
                mock.patch.object(releases, "assets", gh.list_assets),
                mock.patch.object(releases, "download", gh.download),
            ):
                return sync.protected_desktop_releases("o/r", gh.list_releases("o/r"), series=series)

        def channel_files():
            ch = next(r for r in gh.list_releases("o/r") if r["tag_name"] == "desktop-updater")
            return gh.list_assets("o/r", ch["id"])

        run_sync()
        files = channel_files()
        self.assertIn("update.json", files)
        self.assertEqual(gh.download("o/r", files["version.txt"]), b"26.1103.10\n")
        self.assertNotIn("update-s2.json", files)
        self.assertEqual(get_protected(), ["desktop-v26.1103.10", "desktop-v26.1103.9"])

        # 2. Add s2 test-only release: update-s2.json created, version-s2.txt & script NOT created
        gh.add_release("desktop-v26.1103.11", prerelease=True, files=self._make_desktop_files("26.1103.11", 2, test=True))
        run_sync()
        files = channel_files()
        self.assertEqual(json.loads(gh.download("o/r", files["update-s2.json"]))["version"], "26.1103.11")
        self.assertNotIn("version-s2.txt", files)
        self.assertNotIn("byway-desktop-install-linux-s2.sh", files)

        # 3. Add two s2 finals: both s1 and s2 have full feeds and 2-final protection
        gh.add_release("desktop-v26.1103.12", files=self._make_desktop_files("26.1103.12", 2))
        gh.add_release("desktop-v26.1103.13", files=self._make_desktop_files("26.1103.13", 2))
        run_sync()
        files = channel_files()
        self.assertEqual(gh.download("o/r", files["version-s2.txt"]), b"26.1103.13\n")
        self.assertIn("byway-desktop-install-linux-s2.sh", files)
        self.assertEqual(
            get_protected(),
            ["desktop-v26.1103.10", "desktop-v26.1103.9", "desktop-v26.1103.13", "desktop-v26.1103.12"],
        )

        # 4. Withdraw both s2 finals while test 26.1103.11 remains -> stale version-s2.txt & script REMOVED
        for r in gh.releases.values():
            if r["tag_name"] in ("desktop-v26.1103.12", "desktop-v26.1103.13"):
                r["prerelease"] = True
        run_sync()
        files = channel_files()
        self.assertEqual(json.loads(gh.download("o/r", files["update-s2.json"]))["version"], "26.1103.11")
        self.assertNotIn("version-s2.txt", files)
        self.assertNotIn("byway-desktop-install-linux-s2.sh", files)

        # 5. Withdraw ALL s1 releases -> empty candidate sentinel 0.0.0 written to update.json, version.txt/script removed
        for r in gh.releases.values():
            if r["tag_name"] in ("desktop-v26.1103.9", "desktop-v26.1103.10"):
                r["prerelease"] = True
        run_sync()
        files = channel_files()
        empty = json.loads(gh.download("o/r", files["update.json"]))
        self.assertEqual(empty, {"version": "0.0.0", "platforms": {}})
        self.assertNotIn("version.txt", files)
        self.assertNotIn("byway-desktop-install-linux.sh", files)
        # s2 stays intact
        self.assertEqual(json.loads(gh.download("o/r", files["update-s2.json"]))["version"], "26.1103.11")

        # 6. Retire s1, as the live config does -> all s1 channel files removed
        retired_s1 = releases.DESKTOP_SERIES
        run_sync(series=retired_s1)
        files = channel_files()
        self.assertNotIn("update.json", files)
        self.assertNotIn("version.txt", files)
        self.assertNotIn("byway-desktop-install-linux.sh", files)
        self.assertEqual(get_protected(series=retired_s1), ["desktop-v26.1103.11"])

    def test_protected_releases_handles_interrupted_rename_and_unmappable_version(self) -> None:
        gh = FakeGitHub()
        gh.add_release("desktop-v26.1103.11", files=self._make_desktop_files("26.1103.11", 2))
        gh.add_release("desktop-v26.1103.12", files=self._make_desktop_files("26.1103.12", 2))
        gh.add_release("desktop-v26.1103.13", prerelease=True, files=self._make_desktop_files("26.1103.13", 2, test=True))
        gh.add_release("desktop-v26.1103.14", prerelease=True, files=self._make_desktop_files("26.1103.14", 2, test=True))
        ch = gh.add_release(
            "desktop-updater",
            prerelease=True,
            files={
                "update-s2.json.next": self._make_desktop_files("26.1103.14", 2, test=True)["update.json"],
            },
        )
        with (
            mock.patch.object(releases, "assets", side_effect=gh.list_assets),
            mock.patch.object(releases, "download", side_effect=gh.download),
            mock.patch.object(sync, "assets", side_effect=gh.list_assets),
            mock.patch.object(sync, "download", side_effect=gh.download),
        ):
            # Only .next exists (interrupted rename) -> must exit non-zero
            with self.assertRaises(SystemExit):
                sync.protected_desktop_releases("o/r", gh.list_releases("o/r"))

            # Both live (.13) and .next (.14) exist -> both protected alongside finals
            gh.add_asset(ch["id"], "update-s2.json", self._make_desktop_files("26.1103.13", 2, test=True)["update.json"])
            prot = sync.protected_desktop_releases("o/r", gh.list_releases("o/r"))
            self.assertEqual(
                prot,
                ["desktop-v26.1103.13", "desktop-v26.1103.14", "desktop-v26.1103.12", "desktop-v26.1103.11"],
            )

            # Unmappable live version -> must exit non-zero
            bad_doc = json.dumps({"version": "26.1103.99-beta", "fork": {"format": 2}, "platforms": {}}).encode()
            gh.assets[ch["id"]].pop("update-s2.json.next")
            gh.assets[ch["id"]].pop("update-s2.json")
            gh.add_asset(ch["id"], "update-s2.json", bad_doc)
            with self.assertRaises(SystemExit):
                sync.protected_desktop_releases("o/r", gh.list_releases("o/r"))

        # validate_desktop_update_json rejects version mismatching tag
        ok, msg = releases.validate_desktop_update_json(
            "desktop-v26.1103.13",
            json.dumps({"version": "26.1103.13-beta", "fork": {"format": 2}}).encode(),
        )
        self.assertFalse(ok)
        self.assertIn("does not match tag version", msg)

    def test_write_readback_mismatch_isolates_s1_from_s2(self) -> None:
        gh = FakeGitHub()
        gh.add_release("core-v26.1111.24", body=releases.CORE_GATE_MARKER, files=make_core_files("v26.1111.24", fmt=1))
        gh.add_release("core-v26.1111.25", body=releases.CORE_GATE_MARKER, files=make_core_files("v26.1111.25", fmt=2))
        orig_assets = gh.list_assets

        def flaky_assets(repo, rid):
            res = orig_assets(repo, rid)
            rel = gh.releases[rid]
            if rel["tag_name"] == "core-latest" and "version.txt" in res:
                # Corrupt readback digest for s1 version.txt only
                res["version.txt"]["digest"] = "sha256:" + "0" * 64
            return res

        with (
            mock.patch.object(releases, "assets", side_effect=orig_assets),
            mock.patch.object(releases, "download", side_effect=gh.download),
            mock.patch.object(sync, "api", side_effect=gh.api),
            mock.patch.object(sync, "assets", side_effect=flaky_assets),
            mock.patch.object(sync, "download", side_effect=gh.download),
            mock.patch.object(sync, "upload", side_effect=gh.upload),
        ):
            with self.assertRaises(SystemExit):
                sync.sync_core("o/r", gh.list_releases("o/r"))
        ch = next(r for r in gh.list_releases("o/r") if r["tag_name"] == "core-latest")
        files = orig_assets("o/r", ch["id"])
        self.assertEqual(gh.download("o/r", files["version-s2.txt"]), b"v26.1111.25\n")


if __name__ == "__main__":
    unittest.main()
