#!/usr/bin/env bash
# GitHub Release steps for the Android APK (#2409).
#
# .github/workflows/android-build.yml uses this script. You can also run the
# read-only commands on a dev host with the gh CLI.
#
#   scripts/android-release.sh find <mobile-tree> [release|debug]
#       Print the tag of a build of this mobile/ tree. With "debug", a
#       release-signed build also matches. Prints nothing if there is none.
#   scripts/android-release.sh publish <version> <commit> <tree> <signing> <notes-file> <apk>...
#       Create the prerelease android-<version> with the APKs. The file name of
#       each APK is its asset name: remotesupport.apk (arm64-v8a) and
#       remotesupport-x86_64.apk (emulator) (#2478).
#   scripts/android-release.sh latest <version> <commit> <apk>...
#       Move the prerelease android-latest to this build. remotesupport.apk
#       becomes remotesupport-latest.apk, remotesupport-<abi>.apk becomes
#       remotesupport-latest-<abi>.apk.
#   scripts/android-release.sh mark <tree> <deployed-commit>
#       Make the build of this mobile/ tree the release (not prerelease, latest).
#       Other releases become prereleases again, so that prune can remove them.
#   scripts/android-release.sh prune [keep]
#       Delete android-YYMMDD_HHMMSS prereleases older than the newest <keep> (10).
#       It never deletes a release that is not a prerelease (the current release).
#
# Each versioned release body has the line "build-key: <mobile-tree>-<signing>".
# The tree is `git rev-parse <commit>:mobile`. Two commits with the same mobile/
# tree give the same APK, so a deploy of a backend-only commit finds the build.
#
# Environment: GH_TOKEN (in CI) and GH_REPO (default jcl5m1/RemoteSupportLiveKit).
set -euo pipefail

export GH_REPO=${GH_REPO:-jcl5m1/RemoteSupportLiveKit}
TAG_GLOB='^android-[0-9]{6}_[0-9]{6}$'

# All versioned Android releases: "tag<TAB>prerelease<TAB>build-key", newest tag first.
list_builds() {
  gh api --paginate "repos/$GH_REPO/releases?per_page=100" --jq '
    .[] | select(.tag_name | test("'"$TAG_GLOB"'"))
    | [.tag_name, (.prerelease | tostring),
       ((.body // "") | capture("build-key: (?<k>[0-9a-f]+-(release|debug))").k // "")]
    | @tsv' | sort -r
}

cmd_find() {
  local tree=$1 signing=${2:-release} tag _pre key
  while IFS=$'\t' read -r tag _pre key; do
    if [ "$key" = "$tree-release" ] || { [ "$signing" = debug ] && [ "$key" = "$tree-debug" ]; }; then
      echo "$tag"; return 0
    fi
  done < <(list_builds)
}

cmd_publish() {
  local version=$1 commit=$2 tree=$3 signing=$4 notes=$5
  shift 5
  [ $# -gt 0 ] || { echo "publish: no APK" >&2; exit 2; }
  local dir; dir=$(mktemp -d)
  { cat "$notes"; echo; echo "build-key: $tree-$signing"; } > "$dir/notes.md"
  gh release create "android-$version" "$@" \
    --target "$commit" --prerelease --latest=false \
    --title "Android $version" --notes-file "$dir/notes.md"
  rm -rf "$dir"
}

# Asset name on android-latest: remotesupport.apk -> remotesupport-latest.apk,
# remotesupport-<abi>.apk -> remotesupport-latest-<abi>.apk.
latest_name() {
  local base; base=$(basename "$1" .apk)
  echo "remotesupport-latest${base#remotesupport}.apk"
}

cmd_latest() {
  local version=$1 commit=$2
  shift 2
  [ $# -gt 0 ] || { echo "latest: no APK" >&2; exit 2; }
  local dir; dir=$(mktemp -d)
  local apk name assets=() links=""
  for apk in "$@"; do
    name=$(latest_name "$apk")
    cp "$apk" "$dir/$name"
    assets+=("$dir/$name")
    links+="- https://github.com/$GH_REPO/releases/download/android-latest/$name"$'\n'
  done
  cat > "$dir/notes.md" <<EOF
This prerelease always has the newest Android build from main.
It has the same APKs as [android-$version](https://github.com/$GH_REPO/releases/tag/android-$version) (commit $commit).
remotesupport-latest.apk is for phones (arm64-v8a). remotesupport-latest-x86_64.apk is for the Android emulator.

Stable download links:

$links
EOF
  if gh release view android-latest >/dev/null 2>&1; then
    gh api -X PATCH "repos/$GH_REPO/git/refs/tags/android-latest" -f sha="$commit" -F force=true >/dev/null
    gh release upload android-latest "${assets[@]}" --clobber
    gh release edit android-latest --prerelease --latest=false \
      --title "Android latest build ($version)" --notes-file "$dir/notes.md"
  else
    gh release create android-latest "${assets[@]}" \
      --target "$commit" --prerelease --latest=false \
      --title "Android latest build ($version)" --notes-file "$dir/notes.md"
  fi
  rm -rf "$dir"
}

cmd_mark() {
  local tree=$1 deployed=$2 tag
  tag=$(cmd_find "$tree" release)
  [ -n "$tag" ] || tag=$(cmd_find "$tree" debug)
  [ -n "$tag" ] || { echo "no build of mobile tree $tree" >&2; exit 1; }
  local body; body=$(gh release view "$tag" --json body --jq .body | grep -v '^Deployed to production:' || true)
  local dir; dir=$(mktemp -d)
  printf '%s\n\nDeployed to production: %s (deployed commit %s)\n' \
    "$body" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$deployed" > "$dir/notes.md"
  gh release edit "$tag" --prerelease=false --latest --notes-file "$dir/notes.md"
  rm -rf "$dir"
  echo "release: $tag"
  local other pre _key
  while IFS=$'\t' read -r other pre _key; do
    if [ "$other" != "$tag" ] && [ "$pre" = false ]; then
      gh release edit "$other" --prerelease --latest=false >/dev/null
      echo "old release $other is a prerelease again"
    fi
  done < <(list_builds)
}

cmd_prune() {
  local keep=${1:-10} n=0 tag pre _key
  while IFS=$'\t' read -r tag pre _key; do
    [ "$pre" = true ] || continue
    n=$((n + 1))
    if [ "$n" -gt "$keep" ]; then
      echo "delete $tag"
      gh release delete "$tag" --cleanup-tag --yes
    fi
  done < <(list_builds)
}

case "${1:-}" in
  find) shift; cmd_find "$@" ;;
  publish) shift; cmd_publish "$@" ;;
  latest) shift; cmd_latest "$@" ;;
  mark) shift; cmd_mark "$@" ;;
  prune) shift; cmd_prune "$@" ;;
  *) sed -n '2,29p' "$0"; exit 2 ;;
esac
