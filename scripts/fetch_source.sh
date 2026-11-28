#!/usr/bin/env bash
# Fetches the tag RELEASE_TAG of the repository SRC_REPO into <dir>, authenticated by SRC_TOKEN,
# and writes the commit to <dir>.sha. With ALSO_TAG set, that tag is fetched too, with the full
# history of both. Nothing of git's output reaches the log, and the commits are masked before
# anything else can print them.
set -euo pipefail
dest=${1:?usage: fetch_source.sh <dir>}
: "${SRC_REPO:?}" "${SRC_TOKEN:?}" "${RELEASE_TAG:?}"

rm -rf "$dest"
mkdir -p "$dest"
# set -e does not apply in a function called as a condition, so each step checks its result
fetch() {
	local url="https://x-access-token:${SRC_TOKEN}@github.com/${SRC_REPO}.git"
	git -C "$dest" init -q || return 1
	git -C "$dest" config core.autocrlf false || return 1
	git -C "$dest" config advice.detachedHead false || return 1
	if [ -n "${ALSO_TAG:-}" ]; then
		git -C "$dest" fetch -q --atomic --no-tags "$url" \
			"refs/tags/${RELEASE_TAG}:refs/tags/${RELEASE_TAG}" "refs/tags/${ALSO_TAG}:refs/tags/${ALSO_TAG}" || return 1
		git -C "$dest" checkout -q "refs/tags/${RELEASE_TAG}" || return 1
	else
		git -C "$dest" fetch -q --depth 1 --no-tags "$url" "refs/tags/${RELEASE_TAG}" || return 1
		git -C "$dest" checkout -q FETCH_HEAD || return 1
	fi
}
if ! fetch >/dev/null 2>&1; then
	echo "fetching the source of ${RELEASE_TAG} failed" >&2
	exit 1
fi
mask() {
	echo "::add-mask::$1"
	echo "::add-mask::${1:0:7}"
}
sha="$(git -C "$dest" rev-parse HEAD)"
mask "$sha"
if [ -n "${ALSO_TAG:-}" ]; then
	mask "$(git -C "$dest" rev-parse "refs/tags/${ALSO_TAG}^{commit}")"
fi
echo "$sha" >"${dest}.sha"
echo "fetched ${RELEASE_TAG}"
