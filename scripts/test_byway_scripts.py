#!/usr/bin/env python3
"""Unit tests for releases.py, publish.py, and sync.py."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import publish
import releases
import sync


class FakeGitHub:
    """In-memory mock for releases.py GitHub API primitives."""

    def __init__(self) -> None:
        self.next_id = 1
        self.releases: dict[int, dict] = {}
        self.assets: dict[int, dict[str, dict]] = {}
        self.blobs: dict[int, bytes] = {}
        self.calls: list[tuple] = []

    def add_release(self, tag: str, *, draft: bool = False, prerelease: bool = False, files: dict[str, bytes] | None = None) -> dict:
        rid = self.next_id
        self.next_id += 1
        rel = {"id": rid, "tag_name": tag, "draft": draft, "prerelease": prerelease}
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


class TestReleasesComplete(unittest.TestCase):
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
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            d = self._prep_dir(tmp, b"wrong-apk")
            with (
                mock.patch.dict(os.environ, {"APPROVED_APK_SHA256": "0" * 64}),
                mock.patch.object(publish, "releases", gh.list_releases),
                mock.patch.object(publish, "api", gh.api),
            ):
                with self.assertRaises(SystemExit):
                    publish.main("o/r", "android-v26.1126.15", d)
                self.assertEqual(gh.calls, [])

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
                # Idempotent re-run with identical bytes succeeds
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
        # Default series has version.txt retired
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

            # Default config has old series retired -> version.txt removed, version-s2.txt kept
            sync.sync_android("o/r", gh.list_releases("o/r"))
            ufiles = gh.list_assets("o/r", updater["id"])
            self.assertNotIn("version.txt", ufiles)
            self.assertEqual(gh.download("o/r", ufiles["version-s2.txt"]), b"26.1126.15\n")
            self.assertEqual(
                sync.protected_android_releases("o/r", gh.list_releases("o/r")),
                ["android-v26.1126.15"],
            )

            # Withdraw 26.1126.15 (twice, verifying idempotency) -> version-s2.txt removed, never falls back to 26.1126.14
            sync.withdraw("o/r", gh.list_releases("o/r"), "android", "android-v26.1126.15")
            sync.withdraw("o/r", gh.list_releases("o/r"), "android", "android-v26.1126.15")
            sync.sync_android("o/r", gh.list_releases("o/r"))
            ufiles = gh.list_assets("o/r", updater["id"])
            self.assertNotIn("version.txt", ufiles)
            self.assertNotIn("version-s2.txt", ufiles)


if __name__ == "__main__":
    unittest.main()
