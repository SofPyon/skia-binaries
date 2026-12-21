#!/usr/bin/env bash
# Packages the Windows slices as SwiftPM artifact bundles (SE-0482's `staticLibrary` artifact
# type, implemented in Swift 6.2), one bundle per library, each carrying both architectures as
# variants (aarch64-unknown-windows-msvc and x86_64-unknown-windows-msvc).
#
# Like the xcframeworks and Linux artifact bundles, the bundles carry no module map
# (`staticLibraryMetadata` has no `moduleMapPath`), so the consuming package declares the module
# itself; see modulemap/ and README.md for why.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck disable=SC1090,SC1091  # skia.lock's path is resolved at runtime; shellcheck can't follow it statically
source "${ROOT_DIR}/skia.lock"

usage() {
  cat <<'USAGE' >&2
usage: make-windows-artifactbundle.sh [--dist <dir>]

Builds lib{SkiaSharp,HarfBuzzSharp}-windows.artifactbundle.zip from
work/skia/out/windows-{arm64,x64}/merged/{SkiaSharp,HarfBuzzSharp}.lib and
writes their checksums into <dir>/CHECKSUMS.txt (default: dist), replacing
earlier entries for the same assets.
USAGE
}

DIST_DIR="${ROOT_DIR}/dist"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dist)
      [ "$#" -ge 2 ] || {
        echo "ERROR: --dist requires a value" >&2
        exit 1
      }
      DIST_DIR="$(cd "$2" && pwd)"
      shift 2
      ;;
    --help | -h)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument '$1'" >&2
      usage
      exit 1
      ;;
  esac
done

WORK_DIR="${ROOT_DIR}/work"
SKIA_DIR="${WORK_DIR}/skia"
CHECKSUMS_FILE="${DIST_DIR}/CHECKSUMS.txt"
# `153.0.2` for skia-m153-2: the milestone, then the release sequence number.
BUNDLE_VERSION="${SKIA_MILESTONE}.0.${RELEASE_TAG##*-}"

for ARCH in arm64 x64; do
  MERGED_DIR="${SKIA_DIR}/out/windows-${ARCH}/merged"
  for NAME in SkiaSharp HarfBuzzSharp; do
    if [ ! -f "${MERGED_DIR}/${NAME}.lib" ]; then
      echo "ERROR: ${MERGED_DIR}/${NAME}.lib not found - run scripts/build-slice.sh windows-${ARCH} first" >&2
      exit 1
    fi
  done
done

if [ ! -f "${WORK_DIR}/BUILD-INFO.txt" ]; then
  echo "ERROR: ${WORK_DIR}/BUILD-INFO.txt not found - run scripts/fetch.sh first" >&2
  exit 1
fi

mkdir -p "${DIST_DIR}"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

# `swift package compute-checksum` is what a consumer's `.binaryTarget(checksum:)` must match.
# It insists on running inside a package, so a throwaway one stands in.
PKG_DIR="${TMP_DIR}/checksum-helper"
mkdir -p "${PKG_DIR}"
cat > "${PKG_DIR}/Package.swift" <<'EOF'
// swift-tools-version:5.9
import PackageDescription
let package = Package(name: "checksum-helper", targets: [])
EOF

# Replaces the three-line block for one asset in CHECKSUMS.txt, or appends it if absent, so that
# a re-run leaves one entry per asset.
write_checksum_entry() {
  local asset="$1" swiftpm_checksum="$2" sha256="$3"
  local tmp_file="${TMP_DIR}/CHECKSUMS.new"
  : > "${tmp_file}"
  if [ -f "${CHECKSUMS_FILE}" ]; then
    awk -v asset="${asset}" '
      $0 == asset { skipping = 1; next }
      skipping && /^[[:space:]]/ { next }
      { skipping = 0; print }
    ' "${CHECKSUMS_FILE}" > "${tmp_file}"
  fi
  {
    echo "${asset}"
    echo "  swift-package-checksum: ${swiftpm_checksum}"
    echo "  sha256:                 ${sha256}"
  } >> "${tmp_file}"
  mv "${tmp_file}" "${CHECKSUMS_FILE}"
}

for NAME in SkiaSharp HarfBuzzSharp; do
  BUNDLE_NAME="lib${NAME}-windows.artifactbundle"
  BUNDLE_DIR="${DIST_DIR}/${BUNDLE_NAME}"
  echo "== Assembling ${BUNDLE_NAME} =="
  rm -rf "${BUNDLE_DIR}"
  mkdir -p "${BUNDLE_DIR}/Headers" "${BUNDLE_DIR}/windows-arm64" "${BUNDLE_DIR}/windows-x64"

  if [ "${NAME}" = "SkiaSharp" ]; then
    mkdir -p "${BUNDLE_DIR}/Headers/include/c" "${BUNDLE_DIR}/Headers/include/skb"
    cp "${SKIA_DIR}"/include/c/*.h "${BUNDLE_DIR}/Headers/include/c/"
    cp "${ROOT_DIR}"/capi/include/skb/*.h "${BUNDLE_DIR}/Headers/include/skb/"
  else
    mkdir -p "${BUNDLE_DIR}/Headers/harfbuzz"
    find "${SKIA_DIR}/third_party/externals/harfbuzz/src" -maxdepth 1 -name 'hb*.h' \
      -exec cp {} "${BUNDLE_DIR}/Headers/harfbuzz/" \;
  fi

  cp "${SKIA_DIR}/out/windows-arm64/merged/${NAME}.lib" "${BUNDLE_DIR}/windows-arm64/"
  cp "${SKIA_DIR}/out/windows-x64/merged/${NAME}.lib" "${BUNDLE_DIR}/windows-x64/"
  cp "${WORK_DIR}/BUILD-INFO.txt" "${BUNDLE_DIR}/BUILD-INFO.txt"

  cat > "${BUNDLE_DIR}/info.json" <<JSON
{
  "schemaVersion": "1.0",
  "artifacts": {
    "lib${NAME}": {
      "type": "staticLibrary",
      "version": "${BUNDLE_VERSION}",
      "variants": [
        {
          "path": "windows-arm64/${NAME}.lib",
          "supportedTriples": ["aarch64-unknown-windows-msvc"],
          "staticLibraryMetadata": {
            "headerPaths": ["Headers"]
          }
        },
        {
          "path": "windows-x64/${NAME}.lib",
          "supportedTriples": ["x86_64-unknown-windows-msvc"],
          "staticLibraryMetadata": {
            "headerPaths": ["Headers"]
          }
        }
      ]
    }
  }
}
JSON

  ZIP_PATH="${DIST_DIR}/${BUNDLE_NAME}.zip"
  rm -f "${ZIP_PATH}"
  (
    cd "${DIST_DIR}"
    if command -v ditto >/dev/null 2>&1; then
      ditto -c -k --keepParent "${BUNDLE_NAME}" "${BUNDLE_NAME}.zip"
    else
      zip -r -q -X "${BUNDLE_NAME}.zip" "${BUNDLE_NAME}"
    fi
  )
  rm -rf "${BUNDLE_DIR}"

  SWIFTPM_CHECKSUM="$(cd "${PKG_DIR}" && swift package compute-checksum "${ZIP_PATH}")"
  SHA256="$(shasum -a 256 "${ZIP_PATH}" | awk '{print $1}')"
  write_checksum_entry "${BUNDLE_NAME}.zip" "${SWIFTPM_CHECKSUM}" "${SHA256}"
  echo "Wrote ${ZIP_PATH} (swift-package-checksum ${SWIFTPM_CHECKSUM})"
done

echo "== Done =="
cat "${CHECKSUMS_FILE}"
