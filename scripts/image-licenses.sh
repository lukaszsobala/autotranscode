#!/usr/bin/env bash
# The licences of what scripts/bootstrap.sh compiled, and where its source is, for
# the Docker image: whoever distributes the image distributes those binaries. Run by
# the Dockerfile with the build trees still there (KEEP_BUILD_DIR=1):
#
#   image-licenses.sh DIRECTORY
#
# Debian's and Jellyfin's packages carry theirs in /usr/share/doc.
set -euo pipefail

out=${1:?usage: image-licenses.sh DIRECTORY}
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
build=${BUILD_DIR:?}
cargo=${CARGO_HOME:-$HOME/.cargo}

# Copy a source tree's licence files, keeping their places in it. Fails if it has none.
collect() {
  local tree=$1 dest=$2 file found=0
  while IFS= read -r -d '' file; do
    install -D -m 644 "$tree/$file" "$dest/$file"
    found=1
  done < <(cd "$tree" && find . -maxdepth 4 \( -name .git -o -name target -o -name Build -o -name build \) -prune \
             -o -type f \( -iname 'licen[sc]e*' -o -iname 'copying*' -o -iname 'copyright*' \
                           -o -iname 'patents*' -o -iname 'notice*' -o -iname 'unlicense*' \) \
             ! -name '*.py' ! -name '*.rs' ! -name '*.c' ! -name '*.h' -print0)
  [[ $found == 1 ]]
}

rm -rf "$out"
mkdir -p "$out/licenses" "$out/build"
for tree in SVT-AV1 SVT-AV1-Essential zimg vapoursynth lsmash-works grav1synth-*; do
  for dir in "$build"/$tree; do
    collect "$dir" "$out/licenses/$(basename "$dir")" \
      || { echo "no licence found in $dir" >&2; exit 1; }
  done
done
for dir in "$cargo"/git/checkouts/*/*/; do
  name=$(basename "$(dirname "$dir")")
  collect "$dir" "$out/licenses/${name%-*}" || { echo "no licence found in $dir" >&2; exit 1; }
done
# Some crates ship no licence file and only name their licence in Cargo.toml, so
# every crate's is listed.
for dir in "$cargo"/registry/src/*/*/; do
  name=$(basename "$dir")
  collect "$dir" "$out/licenses/crates/$name" || true
  printf '%s: %s\n' "$name" "$(sed -nE 's/^license(-file)? = "(.*)"$/\2/p' "$dir/Cargo.toml" | head -1)"
done | sort > "$out/licenses/crates.txt"
[[ -s $out/licenses/crates.txt ]] || { echo "no crates found in $cargo" >&2; exit 1; }
# The Rust standard library, which every Rust program holds a copy of. Not the
# compiler's own list beside it, which is 14 MB and covers nothing in the image.
install -D -m 644 "$("$cargo/bin/rustc" --print sysroot)/share/doc/rust/COPYRIGHT-library.html" \
  "$out/licenses/rust/COPYRIGHT-library.html"

cp "$here/bootstrap.sh" "$here/toolchain.toml" "$here"/grav1synth-*.patch "$out/build/"

pin() {
  awk -v section="[$1]" '
    /^\[/ { inside = ($1 == section); next }
    inside && $1 == "version" { sub(/^[^"]*"/, ""); sub(/".*$/, ""); print; exit }
  ' "$here/toolchain.toml"
}
grav1synth=$(pin grav1synth)
cat > "$out/README" <<END
autotranscode itself is 0BSD: https://github.com/lukaszsobala/autotranscode

This image also holds the programs it runs, each under its own licence.

Compiled for the image, by build/bootstrap.sh with the versions in
build/toolchain.toml. The licences are in licenses/, the source is at:

  SVT-AV1 $(pin svtav1)
    https://github.com/AOMediaCodec/SVT-AV1/tree/v$(pin svtav1)
  SvtFgEssential
    https://github.com/nekotrix/SVT-AV1-Essential/tree/$(pin svtfg)
  Av1an $(pin av1an) (GPL-3.0)
    https://github.com/rust-av/Av1an/tree/v$(pin av1an)
  grav1synth ${grav1synth%%+*}, changed by build/grav1synth-${grav1synth%%+*}-grain-flag.patch
    https://static.crates.io/crates/grav1synth/grav1synth-${grav1synth%%+*}.crate
  av-scenechange $(pin scenechange)
    https://static.crates.io/crates/av-scenechange/av-scenechange-$(pin scenechange).crate
  VapourSynth R$(pin vapoursynth) (LGPL-2.1 or later)
    https://github.com/vapoursynth/vapoursynth/tree/R$(pin vapoursynth)
  zimg $(pin zimg)
    https://github.com/sekrit-twc/zimg/tree/release-$(pin zimg)
  L-SMASH-Works, with the l-smash, obuparse and xxHash it names as submodules
    https://github.com/HomeOfAviSynthPlusEvolution/L-SMASH-Works/tree/$(pin lsmash)
  Rust crates, at the versions in licenses/crates.txt
    https://static.crates.io/crates/NAME/NAME-VERSION.crate

Installed as packages. The licences are in /usr/share/doc/PACKAGE/copyright, and
"dpkg-query -W" lists the versions. The source is at:

  jellyfin-ffmpeg (GPL-3.0 or later)
    https://github.com/jellyfin/jellyfin-ffmpeg/releases
  Debian's packages
    https://snapshot.debian.org
END
