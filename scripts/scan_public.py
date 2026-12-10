"""Checks that files about to be made public contain none of the masked strings.

usage: scan_public.py <dir>

MASKS holds the strings, one per line, compared case-insensitively against each file's path,
the text of text files, and what the base64 in them decodes to (signatures carry their signed
file name that way). Binary files are not opened. Only the paths of the failing files are
printed, and the runner masks those strings in them.
"""

import base64
import binascii
import os
import re
import sys

TEXT = {".json", ".txt", ".md", ".sh", ".sig"}
MAX_TEXT = 8 << 20
BASE64 = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")


def parse_masks(raw):
    return [line.strip().lower() for line in (raw or "").splitlines() if line.strip()]


def decoded(text):
    for token in BASE64.findall(text):
        try:
            yield base64.b64decode(token + "=" * (-len(token) % 4)).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            continue


def has_masked(text, masks):
    lower = text.lower()
    return any(mask in lower for mask in masks)


def scan_text(text, masks):
    return has_masked(text, masks) or any(has_masked(part, masks) for part in decoded(text))


def scan_directory(top, masks):
    """Returns (checked_count, failing_rel_paths) for files under top."""
    checked, failed = 0, []
    for root, _, files in os.walk(top):
        for name in sorted(files):
            path = os.path.join(root, name)
            rel = os.path.relpath(path, top).replace(os.sep, "/")
            checked += 1
            bad = has_masked(rel, masks)
            if not bad and os.path.splitext(name)[1].lower() in TEXT and os.path.getsize(path) <= MAX_TEXT:
                with open(path, encoding="utf-8", errors="replace") as file:
                    text = file.read()
                bad = scan_text(text, masks)
            if bad:
                failed.append(rel)
    return checked, failed


def scan_memory_files(named_bytes, masks):
    """Scans an in-memory mapping {rel_path: bytes} with the same rules as scan_directory."""
    failed = []
    for rel in sorted(named_bytes):
        data = named_bytes[rel]
        bad = has_masked(rel, masks)
        if not bad and os.path.splitext(rel)[1].lower() in TEXT and len(data) <= MAX_TEXT:
            text = data.decode("utf-8", errors="replace")
            bad = scan_text(text, masks)
        if bad:
            failed.append(rel)
    return failed


def main(top):
    masks = parse_masks(os.environ.get("MASKS", ""))
    if not masks:
        sys.exit("MASKS is empty")

    checked, failed = scan_directory(top, masks)
    if failed:
        print(f"public content check failed in {len(failed)} of {checked} files:")
        for rel in failed:
            print(f"  {rel}")
        sys.exit(1)
    print(f"public content check passed ({checked} files)")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
