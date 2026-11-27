#!/usr/bin/env bash
# Fetches the tag RELEASE_TAG of the repository SRC_REPO into <dir>, authenticated by SRC_TOKEN,
# and writes the commit to <dir>.sha. Nothing of git's output reaches the log, and the commit
# is masked before anything else can print it.
set -euo pipefail
dest=${1:?usage: fetch_source.sh <dir>}
: "${SRC_REPO:?}" "${SRC_TOKEN:?}" "${RELEASE_TAG:?}"

rm -rf "$dest"
mkdir -p "$dest"
fetch() {
	git -C "$dest" init -q
	git -C "$dest" config core.autocrlf false
	git -C "$dest" config advice.detachedHead false
	git -C "$dest" fetch -q --depth 1 --no-tags \
		"https://x-access-token:${SRC_TOKEN}@github.com/${SRC_REPO}.git" "refs/tags/${RELEASE_TAG}"
	git -C "$dest" checkout -q FETCH_HEAD
}
if ! fetch >/dev/null 2>&1; then
	echo "fetching the source of ${RELEASE_TAG} failed" >&2
	exit 1
fi
sha="$(git -C "$dest" rev-parse HEAD)"
echo "::add-mask::${sha}"
echo "::add-mask::${sha:0:7}"
echo "$sha" >"${dest}.sha"
echo "fetched ${RELEASE_TAG}"
