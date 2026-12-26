#!/usr/bin/env bash
# An open model served on this machine for the agent in the Kubernetes test: llama.cpp (MIT) with
# Qwen3.5 (Apache-2.0). No account, no key. Linux x86_64.
#
#   deploy/test/model.sh 4B DIR      # listens on port 8081; the log is DIR/model.log
set -euo pipefail

size=${1:?2B or 4B}
into=${2:?a folder for the server and the model}
build=b13718
case $size in
  2B) rev=f6d5376be1edb4d416d56da11e5397a961aca8ae
      sum=aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223 ;;
  4B) rev=e87f176479d0855a907a41277aca2f8ee7a09523
      sum=00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4 ;;
  *) echo "no such model: $size" >&2; exit 2 ;;
esac
file=Qwen3.5-$size-Q4_K_M.gguf
mkdir -p "$into"

if [ ! -x "$into/llama/llama-server" ]; then
  curl -sSfL -o "$into/llama.tar.gz" \
    "https://github.com/ggml-org/llama.cpp/releases/download/$build/llama-$build-bin-ubuntu-x64.tar.gz"
  echo "0aeb71e7a2227da4e52ce64b9af50a5eb7d232730f846cd3d586392cbd50e0ff  $into/llama.tar.gz" | sha256sum -c -
  mkdir -p "$into/llama"
  tar -xzf "$into/llama.tar.gz" -C "$into/llama" --strip-components=1
fi
if [ ! -f "$into/$file" ]; then
  curl -sSfL -o "$into/$file" "https://huggingface.co/unsloth/Qwen3.5-$size-GGUF/resolve/$rev/$file"
  echo "$sum  $into/$file" | sha256sum -c -
fi

LD_LIBRARY_PATH="$into/llama" nohup "$into/llama/llama-server" --model "$into/$file" --alias qwen \
  --host 0.0.0.0 --port 8081 --ctx-size 16384 --parallel 1 --threads "$(nproc)" --jinja \
  --chat-template-kwargs '{"enable_thinking":false}' --temp 0.2 >"$into/model.log" 2>&1 &
for _ in $(seq 120); do
  curl -sf http://127.0.0.1:8081/health >/dev/null && exit 0
  sleep 1
done
tail -50 "$into/model.log" >&2
exit 1
