#!/usr/bin/env bash
# Build ModelForge Core or its restart helper for the native host architecture.
set -euo pipefail

die() { echo "Error: $*" >&2; exit 2; }

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET=core
MIRROR=tuna
PUSH=false
DRY_RUN=false
REGISTER=true
NOTES=""
TAG=""
REGISTRY="${REGISTRY:-}"
IMAGE_NAMESPACE="${IMAGE_NAMESPACE:-}"
MODELFORGE_HUB_URL="${MODELFORGE_HUB_URL:-http://10.100.121.226:59290}"
MODELFORGE_ADMIN_KEY="${MODELFORGE_ADMIN_KEY:-}"

case "${1:-}" in
    core|restart) TARGET="$1"; shift ;;
esac
while (( $# )); do
    case "$1" in
        --push) PUSH=true; shift; continue ;;
        --no-register) REGISTER=false; shift; continue ;;
        --dry-run) DRY_RUN=true; shift; continue ;;
        --mirror|--registry|--namespace|--tag|--hub-url|--hub-key|--notes)
            [[ -n ${2:-} && $2 != --* ]] || die "Missing value for $1" ;;
        *) die "Usage: $0 [core|restart] [--mirror tencent|tuna|none] [--push] [--registry HOST] [--namespace NS] [--tag TAG] [--hub-url URL] [--hub-key KEY] [--notes TEXT] [--no-register] [--dry-run]" ;;
    esac
    case "$1" in
        --mirror) MIRROR="$2" ;;
        --registry) REGISTRY="$2" ;;
        --namespace) IMAGE_NAMESPACE="$2" ;;
        --tag) TAG="$2" ;;
        --hub-url) MODELFORGE_HUB_URL="$2" ;;
        --hub-key) MODELFORGE_ADMIN_KEY="$2" ;;
        --notes) NOTES="$2" ;;
    esac
    shift 2
done

APT_MIRROR=""
case "${MIRROR}" in
    tencent) PYPI_MIRROR=https://mirrors.tencentyun.com/pypi/simple/ ;;
    tuna)
        PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple/
        APT_MIRROR=mirrors.tuna.tsinghua.edu.cn ;;
    none) PYPI_MIRROR=https://pypi.org/simple/ ;;
    *) die "Unknown mirror: ${MIRROR}" ;;
esac

case "$(uname -m)" in
    arm64|aarch64) ARCH=arm64 ;;
    amd64|x86_64) ARCH=amd64 ;;
    *) die "Only arm64 and amd64 hosts are supported" ;;
esac

if [[ ${TARGET} == restart ]]; then
    TAG="${TAG:-latest}"
elif [[ -z ${TAG} ]]; then
    COMMIT="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
    TAG="mf.$(date +%y%m%d).${COMMIT:0:7}-${ARCH}"
fi
[[ ${TAG} != release.* ]] || die "Official release tags are reserved"
[[ ${TAG} =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]] || die "Invalid image tag"

if ${PUSH}; then
    REGISTRY="${REGISTRY:-bj-warehouse.tencentcloudcr.com}"
    IMAGE_NAMESPACE="${IMAGE_NAMESPACE:-phanthy-motus/modelforge}"
elif [[ ${TARGET} == restart || -z ${REGISTRY} || -z ${IMAGE_NAMESPACE} ]]; then
    REGISTRY=local
    IMAGE_NAMESPACE=modelforge
fi
[[ ${REGISTRY} != -* && ${REGISTRY} != *@* ]] || die "Invalid registry host"
IMAGE="${REGISTRY}/${IMAGE_NAMESPACE}/${TARGET}:${TAG}"

build=(docker build --platform "linux/${ARCH}" --tag "${IMAGE}")
if [[ ${TARGET} == restart ]]; then
    [[ ${TAG} == latest ]] || die "The restart helper requires tag latest"
    build+=(--file "${REPO_ROOT}/deploy/restart/Dockerfile" "${REPO_ROOT}/deploy/restart")
else
    MODELFORGE_HUB_URL="${MODELFORGE_HUB_URL%/}"
    [[ ${MODELFORGE_HUB_URL} =~ ^https?://[^[:space:]@?#]+$ ]] || die "Invalid Hub URL"
    build+=(
        --build-arg "PYPI_MIRROR=${PYPI_MIRROR}"
        --build-arg "APT_MIRROR=${APT_MIRROR:-}"
        --build-arg "IMAGE_TAG=${TAG}"
    )
    if [[ -n ${DOCKER_CLI_URL:-} ]]; then
        build+=(--build-arg "DOCKER_CLI_URL=${DOCKER_CLI_URL}")
    fi
    if [[ -n ${DOCKER_COMPOSE_URL:-} ]]; then
        build+=(--build-arg "DOCKER_COMPOSE_URL=${DOCKER_COMPOSE_URL}")
    fi
    build+=("${REPO_ROOT}/agent-core")
fi

if ${DRY_RUN}; then
    printf 'Target: %s\nImage: %s\n' "${TARGET}" "${IMAGE}"
    for arg in "${build[@]}"; do
        # Docker also accepts name-only environment arguments. Don't print signed URLs.
        case "$arg" in DOCKER_CLI_URL=*|DOCKER_COMPOSE_URL=*) arg="${arg%%=*}" ;; esac
        printf '%q ' "$arg"
    done
    printf '\n'
else
    if ${PUSH} && [[ -n ${REGISTRY_USER:-} && -n ${REGISTRY_PASSWORD:-} ]]; then
        printf '%s\n' "${REGISTRY_PASSWORD}" | docker login "${REGISTRY}" -u "${REGISTRY_USER}" --password-stdin
    fi
    "${build[@]}"
    if ! ${PUSH}; then exit 0; fi
    docker push "${IMAGE}"
fi

if [[ ${TARGET} == restart ]]; then
    if ${DRY_RUN}; then echo 'Registration: null'; fi
    exit 0
fi

printf 'curl -fsSL %q | sudo bash -s -- %q\n' "${MODELFORGE_HUB_URL}/run-pr-image.sh" "${IMAGE}"
if ! ${DRY_RUN} && { ! ${REGISTER} || [[ -z ${MODELFORGE_ADMIN_KEY} ]]; }; then exit 0; fi

# Keep the built-in cards aligned with build_core.sh.
payload="$(python3 - "${IMAGE}" "${TAG}" "${ARCH}" "${NOTES}" <<'PY'
import json
import sys

image, tag, arch, notes = sys.argv[1:]
print(json.dumps({
    "imageRef": image, "registryImage": "core", "tag": tag, "category": "core",
    "acc_arch": "agnostic", "cpu_arch": arch, "name": "Agent Core", "notes": notes,
    "cards": [
        {"name": "decision_core", "type": "controller"},
        {"name": "remote_mic", "type": "sensor"},
        {"name": "remote_message", "type": "sensor"},
        {"name": "remote_audio", "type": "sensor"},
        {"name": "remote_image", "type": "sensor"},
        {"name": "channel_request", "type": "sensor"},
        {"name": "channel_reply", "type": "actuator"},
    ],
}))
PY
)"

if ${DRY_RUN}; then
    printf '%s\n' "${payload}"
else
    # Read the API key from stdin, not curl's argument list.
    printf 'x-api-key: %s\n' "${MODELFORGE_ADMIN_KEY}" | curl -qfsS -o /dev/null \
        -H @- -H 'Content-Type: application/json' --data-binary "${payload}" \
        -- "${MODELFORGE_HUB_URL}/api/admin/register"
fi
