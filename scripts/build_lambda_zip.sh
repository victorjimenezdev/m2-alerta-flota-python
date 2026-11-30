#!/usr/bin/env bash
set -euo pipefail

# Build a clean AWS Lambda deployment ZIP using only the Python standard library.
# Usage:
#   ./scripts/build_lambda_zip.sh                 # Clean ZIP (no .env)
#   ./scripts/build_lambda_zip.sh --include-env   # Private handoff ZIP with .env

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST_DIR="${ROOT_DIR}/dist"
INCLUDE_ENV=false
OUTPUT_ZIP=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --include-env)
            INCLUDE_ENV=true
            shift
            ;;
        --output)
            OUTPUT_ZIP="$2"
            shift 2
            ;;
        *)
            echo "Unknown option: $1" >&2
            echo "Usage: $0 [--include-env] [--output path/to/file.zip]" >&2
            exit 1
            ;;
    esac
done

if [[ -z "${OUTPUT_ZIP}" ]]; then
    if [[ "${INCLUDE_ENV}" == "true" ]]; then
        OUTPUT_ZIP="${DIST_DIR}/m2-alerta-flota-lambda.zip"
    else
        OUTPUT_ZIP="${DIST_DIR}/m2-alerta-flota-lambda-clean.zip"
    fi
fi

mkdir -p "$(dirname "${OUTPUT_ZIP}")"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT

cp "${ROOT_DIR}/lambda_function.py" "${STAGE_DIR}/"
mkdir -p "${STAGE_DIR}/fleet_alerts"
for py_file in "${ROOT_DIR}"/fleet_alerts/*.py; do
    cp "${py_file}" "${STAGE_DIR}/fleet_alerts/"
done

if [[ "${INCLUDE_ENV}" == "true" ]]; then
    if [[ ! -f "${ROOT_DIR}/.env" ]]; then
        echo "Error: ${ROOT_DIR}/.env not found. Create it from .env.example first." >&2
        exit 1
    fi
    cp "${ROOT_DIR}/.env" "${STAGE_DIR}/.env"
fi

# AWS Lambda executes as a non-root sandbox user; packaged files must be 0644
# and directories 0755 so /var/task/.env and modules are readable at runtime.
chmod 755 "${STAGE_DIR}" "${STAGE_DIR}/fleet_alerts"
chmod 644 "${STAGE_DIR}"/lambda_function.py "${STAGE_DIR}"/fleet_alerts/*.py
if [[ -f "${STAGE_DIR}/.env" ]]; then
    chmod 644 "${STAGE_DIR}/.env"
fi

rm -f "${OUTPUT_ZIP}"
(
    cd "${STAGE_DIR}"
    zip -q -r "${OUTPUT_ZIP}" .
)

echo "Built Lambda package: ${OUTPUT_ZIP}"
unzip -l "${OUTPUT_ZIP}"
