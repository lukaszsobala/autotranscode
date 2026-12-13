#!/usr/bin/env bash
# Cut a release: what `autotranscode update` offers machines running an older one.
# Nothing is committed to main directly; the release goes through a pull request.
#
#   scripts/release.sh 0.3.0                      # on the release's branch: check, set
#                                                 # the version, test, commit
#   git push, open a pull request, merge it, git switch main, git pull, and then:
#   scripts/release.sh 0.3.0 --publish NOTES.md   # on main: check, test, tag, push the
#                                                 # tag, make the GitHub release page
#
# NOTES.md describes the release on its page; the tools it changes are added below.
# If --publish fails after making the tag, run the same command again: it keeps the
# tag and does what is left.
#
# A release is an annotated tag vX.Y.Z on main, on a commit whose __version__ is
# X.Y.Z. Whatever is on main between releases stays there: `update` only moves a
# checkout from one release to the next. Release whenever autotranscode/toolchain.toml
# changes, since a version names one toolchain.
set -euo pipefail

die() { printf '\033[1;31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }

usage="usage: scripts/release.sh X.Y.Z [--publish NOTES.md]"
version=${1:-}
publish=${2:-}
notes_file=${3:-}
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && $# -le 3 ]] || die "$usage"
[[ -z $publish || $publish == --publish ]] || die "unknown option: $publish ($usage)"
if [[ -n $publish ]]; then
  [[ -s $notes_file ]] || die "the release page needs a description: $usage"
  notes_file=$(realpath "$notes_file")
  command -v gh >/dev/null || die "gh, which makes the release page, is not installed"
fi
tag="v$version"

cd "$(dirname "${BASH_SOURCE[0]}")/.."
python=python3
[[ -x .venv/bin/python ]] && python=.venv/bin/python

branch=$(git branch --show-current)
[[ -z $(git status --porcelain --untracked-files=no) ]] || die "commit or stash your changes first"
git fetch --quiet --tags origin
[[ -z $(git rev-list HEAD..origin/main) ]] || die "$branch is behind origin/main; pull or merge it first"
if [[ -n $publish ]]; then
  [[ $branch == main ]] || die "releases are published from main, once the pull request is merged"
  [[ -z $(git rev-list origin/main..HEAD) ]] || die "main has commits that are not on origin/main"
  grep -q "^__version__ = \"$version\"$" autotranscode/__init__.py \
    || die "main is not at version $version: is the pull request merged?"
else
  [[ -n $branch && $branch != main ]] || die "run this on the release's branch, not on main"
fi
tagged=
if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
  [[ -n $publish ]] || die "$tag exists already"
  git merge-base --is-ancestor "$tag" HEAD || die "$tag exists already, on a commit not on main"
  ! gh release view "$tag" >/dev/null 2>&1 || die "$tag is published already"
  tagged=1
fi

previous=$(git tag --list 'v*' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | grep -vxF "$tag" \
  | sort -V | tail -1 || true)
if [[ -n $previous ]]; then
  newest=$(printf '%s\n%s\n' "${previous#v}" "$version" | sort -V | tail -1)
  [[ $newest == "$version" && ${previous#v} != "$version" ]] \
    || die "$version is not newer than the last release, $previous"
fi

if [[ -z $publish ]]; then
  sed -i.bak -E "s/^__version__ = \".*\"/__version__ = \"$version\"/" autotranscode/__init__.py
  rm -f autotranscode/__init__.py.bak
  grep -q "^__version__ = \"$version\"$" autotranscode/__init__.py || die "could not set the version"
fi

if [[ -z $tagged ]]; then
  printf 'Running the tests\n'
  if ! "$python" -m unittest discover -s tests -q; then
    git checkout -- autotranscode/__init__.py
    die "the tests failed; nothing released"
  fi
fi

if [[ -z $publish ]]; then
  git add autotranscode/__init__.py
  git diff --cached --quiet || git commit -q -m "Release $version"
  printf '%s is at version %s. Push it and open a pull request; once that is merged:\n' \
    "$branch" "$version"
  printf '  git switch main && git pull && scripts/release.sh %s --publish NOTES.md\n' "$version"
  exit 0
fi

# The tools that change since the last release, as `update` will name them; nothing
# when none do.
if [[ -n $tagged ]]; then
  notes=$(git tag --list --format='%(contents:body)' "$tag")
else
  notes=$("$python" - "$previous" <<'EOF'
import subprocess
import sys

from autotranscode import update, versions

previous = sys.argv[1]
new = versions.load()
old = {}
if previous:
    text = subprocess.run(["git", "show", f"{previous}:autotranscode/toolchain.toml"],
                          capture_output=True, text=True, check=False).stdout
    old = versions.parse(text) if text else {}
def short(version):
    return version[:12] if len(version) == 40 else version

tools = {name: pin for name, pin in new.items() if pin.stage not in update.SYSTEM_STAGES}
if not old:
    print("Tools: " + ", ".join(f"{update.NAMES.get(name, name)} {short(pin.version)}"
                                for name, pin in tools.items()))
else:
    moved = [f"{update.NAMES.get(name, name)} "
             f"{short(old[name].version) if name in old else 'new'} -> {short(pin.version)}"
             for name, pin in tools.items()
             if name not in old or old[name].version != pin.version]
    if moved:
        print("Tools: " + ", ".join(moved))
EOF
)
  message=(-m "autotranscode $version")
  [[ -z $notes ]] || message+=(-m "$notes")
  git tag -a "$tag" "${message[@]}"
fi
printf 'Tagged %s on %s\n' "$tag" "$(git rev-parse --short "$tag^{commit}")"
[[ -z $notes ]] || printf '%s\n' "$notes"
git push origin "refs/tags/$tag"
{ printf '%s\n' "$(cat "$notes_file")"; [[ -z $notes ]] || printf '\n%s\n' "$notes"; } \
  | gh release create "$tag" --title "autotranscode $version" --notes-file - --verify-tag \
  || die "no GitHub release page, though the tag, which \`update\` reads, is pushed. Run this again to make the page"
printf 'Next, the Docker image: scripts/docker-publish.sh says how\n'
