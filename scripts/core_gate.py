"""Resolves the latest debranded core baseline, fetches both tags, and enforces the ci/ gate.

usage: core_gate.py <repo> <release_tag> <src_dir> [--fetch-script scripts/fetch_source.sh]
"""

import argparse
import os
import subprocess
import sys

import releases
import sync


def manual_publish_hint(repo):
    return (
        "build, run isolated verification, scan with MASKS, publish locally via "
        "publish.py --expected-manifest <verified-assets.sha256>, then trigger channel sync via "
        f"`gh workflow run sync.yml -R {repo} -f product=core` "
        "(if publish already succeeded, retry sync alone; if Actions is paused, run sync.py once "
        "exclusively locally and trigger sync.yml again once Actions recovers)"
    )


def run_core_gate(
    repo,
    release_tag,
    src_dir,
    *,
    fetch_script="scripts/fetch_source.sh",
    all_releases_fn=None,
    fetch_fn=None,
    diff_fn=None,
):
    if all_releases_fn is None:
        all_releases_fn = releases.releases
    prev_tag = sync.latest_core_baseline(repo, all_releases_fn(repo))
    if not prev_tag:
        sys.exit(f"error: no complete debrand baseline exists yet; {manual_publish_hint(repo)}")
    if prev_tag == release_tag:
        sys.exit(f"error: {release_tag} already matches baseline {prev_tag}; refusing automatic republish")

    if fetch_fn is None:
        def fetch_fn(dest, prev, cand):
            env = os.environ.copy()
            env["ALSO_TAG"] = prev
            env["RELEASE_TAG"] = cand
            res = subprocess.run(["bash", fetch_script, dest], env=env, check=False)
            return res.returncode

    if fetch_fn(src_dir, prev_tag, release_tag) != 0:
        sys.exit(f"error: failed to fetch {prev_tag} and {release_tag}; {manual_publish_hint(repo)}")

    if diff_fn is None:
        def diff_fn(dest, prev, cand):
            res = subprocess.run(
                [
                    "git",
                    "-C",
                    dest,
                    "diff",
                    "--quiet",
                    f"refs/tags/{prev}..refs/tags/{cand}",
                    "--",
                    "ci/",
                ],
                check=False,
            )
            return res.returncode

    rc = diff_fn(src_dir, prev_tag, release_tag)
    if rc == 0:
        print(f"ok: ci/ unchanged since {prev_tag}")
        return prev_tag
    if rc == 1:
        sys.exit(f"error: ci/ changed between {prev_tag} and {release_tag}; {manual_publish_hint(repo)}")
    sys.exit(f"error: git diff failed (exit {rc}) comparing {prev_tag}..{release_tag}; {manual_publish_hint(repo)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Core baseline and ci/ sensitivity gate")
    parser.add_argument("repo")
    parser.add_argument("release_tag")
    parser.add_argument("src_dir")
    parser.add_argument("--fetch-script", default="scripts/fetch_source.sh")
    args = parser.parse_args(argv)
    run_core_gate(args.repo, args.release_tag, args.src_dir, fetch_script=args.fetch_script)


if __name__ == "__main__":
    main()
