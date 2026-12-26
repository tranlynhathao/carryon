#!/usr/bin/env bash
# What agent_chaos.py needs, on a Linux x86_64 machine with Docker, kind, kubectl and helm: the
# model served beside the cluster, the service in it, and the agent's image.
#
#   deploy/test/agent-cluster.sh 4B DIR
set -euo pipefail

size=${1:?2B or 4B}
into=${2:?a folder for what is downloaded}
here=$(cd "$(dirname "$0")" && pwd)
top=$here/../..

"$here/model.sh" "$size" "$into"

codex=$into/codex.tar.gz
curl -sSfL -o "$codex" \
  https://github.com/openai/codex/releases/download/rust-v0.180.0/codex-package-x86_64-unknown-linux-musl.tar.gz
echo "2cb8bcc392ab7d5a18e767bbd7350fbd88d499ada25d6ba7baaf33dc10b70cb2  $codex" | sha256sum -c -
mkdir -p "$into/image/codex"
tar -xzf "$codex" -C "$into/image/codex"

docker build -t carryon:test "$top"
kind create cluster --name carryon --config "$here/kind.yaml" --wait 120s
# The model listens on this machine: pods reach it at the address of the cluster's network.
host=$(docker network inspect kind -f '{{range .IPAM.Config}}{{println .Gateway}}{{end}}' |
  grep -m1 -E '^[0-9]+\.')
sed "s|MODEL_URL|http://$host:8081/v1|" "$here/codex/config.toml" >"$into/image/config.toml"
cp "$here/codex/instructions.md" "$here/codex/hooks.json" "$into/image/"
docker build -t codex-agent:test -f "$here/codex/Dockerfile" "$into/image"
kind load docker-image carryon:test codex-agent:test --name carryon

helm install carryon "$top/deploy/chart" --set dev.enabled=true --set image=carryon --set tag=test \
  --set-json 'nodeSelector={"kubernetes.io/hostname":"carryon-control-plane"}' \
  --set-json 'tolerations=[{"key":"node-role.kubernetes.io/control-plane","operator":"Exists"}]'
kubectl wait --for=condition=Available deploy --all --timeout=300s
kubectl create secret generic agent --from-literal=CARRYON_KEY=dev-key \
  --from-literal=CARRYON_SECRET="$(openssl rand -hex 32)"
