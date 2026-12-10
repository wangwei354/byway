"""The GitHub release operations publish.py and sync.py share, through the gh CLI."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.parse

PRODUCT_TAG_RE = re.compile(r"^(core|desktop|android)-v((0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))$")
ANDROID_TAG_RE = re.compile(r"^android-v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))$")
CORE_TAG_RE = re.compile(r"^core-v((0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# First core version governed by the debrand release gate (strictly newer than legacy v26.1111.23).
DEBRAND_FIRST_VERSION = (26, 1111, 24)
CORE_GATE_MARKER = "release-gate: v2-verified"

CORE_PLAIN_TARGETS = (
    ("byway-core-windows-amd64-v2", "zip"),
    ("byway-core-linux-amd64-v2", "gz"),
    ("byway-core-linux-arm64", "gz"),
    ("byway-core-darwin-arm64", "gz"),
    ("byway-core-darwin-amd64-v2", "gz"),
)

CORE_SIGNED_TARGETS = (
    "byway-core-windows-amd64-v2",
    "byway-core-linux-amd64-v2",
    "byway-core-linux-arm64",
    "byway-core-darwin-arm64",
)


def parse_core_tag(tag):
    """Returns (version_str_with_v, version_tuple) for a core-vX.Y.Z tag, or None."""
    m = CORE_TAG_RE.fullmatch(tag or "")
    if not m:
        return None
    ver_num = (int(m.group(2)), int(m.group(3)), int(m.group(4)))
    return f"v{m.group(1)}", ver_num


def expected_core_assets(version):
    """Returns the exact set of 14 required assets (excluding checksums.txt) for a core version."""
    expected = {"version.txt"}
    for base, ext in CORE_PLAIN_TARGETS:
        expected.add(f"{base}-{version}.{ext}")
    for base in CORE_SIGNED_TARGETS:
        expected.add(f"{base}-{version}.core.zip")
        expected.add(f"{base}-{version}.core.zip.sig")
    return expected


def gh(*args, data=None, binary=False):
    result = subprocess.run(["gh", *args], input=data, capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout if binary else result.stdout.decode()


def api(path, method="GET", body=None):
    args = ["api", "-X", method, path]
    data = None
    if body is not None:
        args += ["--input", "-"]
        data = json.dumps(body).encode()
    out = gh(*args, data=data)
    return json.loads(out) if out.strip() else None


def releases(repo):
    """Every release, drafts included."""
    out = gh("api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100")
    return [r for page in json.loads(out) for r in page]


def assets(repo, release_id):
    out = gh("api", "--paginate", "--slurp", f"repos/{repo}/releases/{release_id}/assets?per_page=100")
    return {a["name"]: a for page in json.loads(out) for a in page}


def download(repo, asset):
    return gh("api", "-H", "Accept: application/octet-stream", f"repos/{repo}/releases/assets/{asset['id']}", binary=True)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def digest(repo, asset):
    """The SHA-256 of an uploaded asset: GitHub's digest, or of its downloaded bytes."""
    value = asset.get("digest") or ""
    if value.startswith("sha256:"):
        return value[len("sha256:"):]
    return sha256(download(repo, asset))


def upload(repo, release_id, name, data):
    # the upload endpoint needs a Content-Length, which gh only sends for a file
    url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={urllib.parse.quote(name)}"
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "asset")
        with open(path, "wb") as file:
            file.write(data)
        out = gh("api", "-X", "POST", "-H", "Content-Type: application/octet-stream", url, "--input", path)
    return json.loads(out)


def parse_checksums(data, *, strict_unique=False):
    """Parses checksums.txt bytes into {filename: lowercase_sha256}; returns None if malformed."""
    listed = {}
    for raw in data.decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            return None
        value, name = parts[0].lower(), parts[1].lstrip("*").strip()
        if not name or not SHA256_RE.fullmatch(value):
            return None
        if strict_unique and name in listed:
            return None
        listed[name] = value
    return listed


def complete(repo, release):
    """Whether a published release holds every required asset matching its checksums.txt."""
    tag = release.get("tag_name") or ""
    if tag.startswith("core-") and tag != "core-latest" and parse_core_tag(tag) is None:
        return False

    files = assets(repo, release["id"])
    if release.get("draft") or "checksums.txt" not in files:
        return False

    core_info = parse_core_tag(tag)
    listed = parse_checksums(
        download(repo, files["checksums.txt"]),
        strict_unique=(core_info is not None),
    )
    if not listed:
        return False

    match = ANDROID_TAG_RE.fullmatch(tag)
    if match:
        expected_apk = f"byway-android-{match.group(1)}-arm64.apk"
        if expected_apk not in listed or expected_apk not in files:
            return False

    if core_info is not None:
        version_str, version_tuple = core_info
        required = expected_core_assets(version_str)
        if set(listed.keys()) != required:
            return False
        if set(files.keys()) != (required | {"checksums.txt"}):
            return False
        if version_tuple >= DEBRAND_FIRST_VERSION:
            body = release.get("body") or ""
            if CORE_GATE_MARKER not in body.splitlines():
                return False

    return all(name in files and digest(repo, files[name]) == value for name, value in listed.items())
