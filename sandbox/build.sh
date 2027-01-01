#!/bin/sh
# Build from a clean Git archive, never a working Hermes home.
set -eu
cd "$(dirname "$0")"
context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
mkdir "$context/hermes"
git -C "${HERMES_SOURCE:?path to a NousResearch/hermes-agent checkout}" archive 4d04303818b61bf3aa09278af48356315515965b >"$context/source.tar"
tar -xf "$context/source.tar" -C "$context/hermes"
rm "$context/source.tar"
cp -RL "${WHISPER_BASE:?Systran/faster-whisper-base snapshot ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66}" "$context/whisper"
cp Dockerfile start.py "$context/"
docker build -t kopyo-hermes:1 "$context"
