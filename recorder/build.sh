#!/usr/bin/env bash
# Test and build the recorder in a container: recorder/build.sh [amd64|arm64]
# Output: recorder/bin/recorder. The Go cache stays in ~/.cache/rs-recorder-go.
set -euo pipefail
ARCH=${1:-$(docker version -f '{{.Server.Arch}}')}
HERE=$(cd "$(dirname "$0")" && pwd)
CACHE=$HOME/.cache/rs-recorder-go
mkdir -p "$CACHE"
docker run --rm --memory 3g --cpus 4 ${HEAVY_UNIT:+--label heavy.unit=$HEAVY_UNIT} \
  --user "$(id -u):$(id -g)" -v "$HERE:/src" -v "$CACHE:/cache" -w /src \
  -e HOME=/cache -e GOMODCACHE=/cache/mod -e GOCACHE=/cache/build \
  -e GOMEMLIMIT=2GiB -e GOFLAGS=-p=4 -e CGO_ENABLED=0 golang:1.26 \
  sh -euc "test -z \"\$(gofmt -l .)\"; go vet ./...; go test ./...;
    GOARCH=$ARCH go build -trimpath -ldflags='-s -w' -o bin/recorder ."
echo "built bin/recorder ($ARCH)"
