#!/usr/bin/env bash
# Build ModelForge Core for the native host architecture. Push only on request.
set -euo pipefail

die() { echo "Error: $*" >&2; exit 2; }

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MIRROR=tuna
PUSH=false
TAG=""
REGISTRY="${REGISTRY:-}"
IMAGE_NAMESPACE="${IMAGE_NAMESPACE:-}"

if [[ ${1:-} == core ]]; then shift; fi
while (( $# )); do
    case "$1" in
        --push) PUSH=true; shift; continue ;;
        --mirror|--registry|--namespace|--tag)
            [[ -n ${2:-} && $2 != -* ]] || die "Missing value for $1" ;;
        *) die "Usage: $0 [core] [--mirror tencent|tuna|none] [--push] [--registry HOST] [--namespace NS] [--tag TAG]" ;;
    esac
    case "$1" in
        --mirror) MIRROR="$2" ;;
        --registry) REGISTRY="$2" ;;
        --namespace) IMAGE_NAMESPACE="$2" ;;
        --tag) TAG="$2" ;;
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

if [[ -z ${TAG} ]]; then
    COMMIT="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
    TAG="mf.$(date +%y%m%d).${COMMIT:0:7}-${ARCH}"
fi
[[ ${TAG} != release.* ]] || die "Official release tags are reserved"
[[ ${TAG} =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]] || die "Invalid image tag"

if [[ -n ${REGISTRY} && -n ${IMAGE_NAMESPACE} ]]; then
    [[ ${REGISTRY} != -* ]] || die "Invalid registry host"
    IMAGE="${REGISTRY}/${IMAGE_NAMESPACE}/core:${TAG}"
elif ${PUSH}; then
    die "--push requires --registry and --namespace (or REGISTRY and IMAGE_NAMESPACE)"
else
    IMAGE="local/modelforge/core:${TAG}"
fi

if ${PUSH} && [[ -n ${REGISTRY_USER:-} && -n ${REGISTRY_PASSWORD:-} ]]; then
    printf '%s\n' "${REGISTRY_PASSWORD}" | docker login "${REGISTRY}" -u "${REGISTRY_USER}" --password-stdin
fi

build_args=(
    --build-arg "PYPI_MIRROR=${PYPI_MIRROR}"
    --build-arg "APT_MIRROR=${APT_MIRROR:-}"
    --build-arg "IMAGE_TAG=${TAG}"
)
if [[ -n ${DOCKER_CLI_URL:-} ]]; then
    build_args+=(--build-arg "DOCKER_CLI_URL=${DOCKER_CLI_URL}")
fi
if [[ -n ${DOCKER_COMPOSE_URL:-} ]]; then
    build_args+=(--build-arg "DOCKER_COMPOSE_URL=${DOCKER_COMPOSE_URL}")
fi

docker build --platform "linux/${ARCH}" "${build_args[@]}" \
    --tag "${IMAGE}" "${REPO_ROOT}/agent-core"

if ${PUSH}; then
    docker push "${IMAGE}"
fi
