#!/usr/bin/env bash
set -euo pipefail

readonly PLUGIN_DIRECTORY="deck_alarm"
readonly ARTIFACT_NAME="DeckAlarm"
readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly STAGING_ROOT="$(mktemp -d)"
readonly PACKAGE_DIR="${STAGING_ROOT}/${PLUGIN_DIRECTORY}"

cleanup() {
  rm -rf "${STAGING_ROOT}"
}
trap cleanup EXIT

cd "${SCRIPT_DIR}"

for command_name in npm zip tar; do
  if ! command -v "${command_name}" >/dev/null 2>&1; then
    printf 'error: %s not found\n' "${command_name}" >&2
    exit 1
  fi
done

npm run build
mkdir -p "${PACKAGE_DIR}"

for package_path in dist main.py package.json plugin.json README.md LICENSE; do
  if [[ ! -e "${package_path}" ]]; then
    printf 'error: package target %s not found\n' "${package_path}" >&2
    exit 1
  fi
  cp -R "${package_path}" "${PACKAGE_DIR}/"
done

find "${PACKAGE_DIR}/dist" -type f -name '*.js.map' -delete
rm -f "${ARTIFACT_NAME}.zip" "${ARTIFACT_NAME}.tar.gz"

(
  cd "${STAGING_ROOT}"
  zip -qr "${SCRIPT_DIR}/${ARTIFACT_NAME}.zip" "${PLUGIN_DIRECTORY}"
  tar -czf "${SCRIPT_DIR}/${ARTIFACT_NAME}.tar.gz" "${PLUGIN_DIRECTORY}"
)

printf 'Built:\n  %s/%s.zip\n  %s/%s.tar.gz\n' "${SCRIPT_DIR}" "${ARTIFACT_NAME}" "${SCRIPT_DIR}" "${ARTIFACT_NAME}"
