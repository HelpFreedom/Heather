#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
root=heather/state/memory-model
mkdir -p -- "$root"
base=https://huggingface.co/intfloat/multilingual-e5-small/resolve/6a0d452/onnx

fetch() {
    local name=$1 digest=$2 tmp
    if [[ -f "$root/$name" ]] && printf '%s  %s\n' "$digest" "$root/$name" | sha256sum -c --status; then
        return
    fi
    tmp=$(mktemp "$root/.download.XXXXXX")
    trap '[[ -z ${tmp:-} ]] || rm -f -- "$tmp"' RETURN
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 12 --max-time 240 --retry 1 --output "$tmp" "$base/$name"
    printf '%s  %s\n' "$digest" "$tmp" | sha256sum -c
    chmod 600 -- "$tmp"
    mv -- "$tmp" "$root/$name"
    tmp=
    trap - RETURN
}

fetch tokenizer.json 0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39
fetch model_qint8_avx512_vnni.onnx dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88
