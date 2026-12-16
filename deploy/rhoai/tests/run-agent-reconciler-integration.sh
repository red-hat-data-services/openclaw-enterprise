#!/usr/bin/env bash
set -euo pipefail

cluster=oce-agent-reconciler-check
if k3d cluster list -o json | jq -e --arg name "$cluster" 'any(.[]; .name == $name)' >/dev/null; then
  echo "Remove or rename the existing $cluster test cluster before starting." >&2
  exit 1
fi

workspace=$(mktemp -d)
export KUBECONFIG="$workspace/kubeconfig"
touch "$KUBECONFIG"
chmod 600 "$KUBECONFIG"

cleanup() {
  local status=$?
  if (( status != 0 )) && [[ -s "$KUBECONFIG" ]]; then
    kubectl -n openclaw-system logs deployment/oce-agent-reconciler --tail=50 || true
  fi
  k3d cluster delete "$cluster"
  rm -r "$workspace"
}
trap cleanup EXIT

k3d cluster create "$cluster" \
  --image "${OCE_TEST_K3S_IMAGE:-docker.io/rancher/k3s:v1.35.9-k3s1@sha256:ec9868c6a38d4e8c1869832fb5fd1eb8473c39794a0b44d2b952e7ba911951bc}" \
  --api-port 127.0.0.1:17563 --no-lb \
  --kubeconfig-update-default=false --kubeconfig-switch-context=false \
  --k3s-arg '--disable=traefik@server:*' --timeout 90s
k3d kubeconfig get "$cluster" > "$KUBECONFIG"

curl --fail --silent --show-error --location --max-time 30 \
  https://github.com/cert-manager/cert-manager/releases/download/v1.20.1/cert-manager.yaml \
  --output "$workspace/cert-manager.yaml"
(
  cd "$workspace"
  printf '%s  %s\n' 08e1efdade16f2132c3d96094280f2deda396af50ade8edeacd7580186465fbe cert-manager.yaml |
    shasum -a 256 --check
)
kubectl apply -f "$workspace/cert-manager.yaml"
kubectl -n cert-manager rollout status deploy/cert-manager-webhook --timeout=90s
kubectl create namespace openclaw-system
kubectl create namespace fixture-envoy
kubectl apply -f deploy/rhoai/tests/agent-reconciler-preview-fixture.yaml
kubectl wait --for=condition=Established --timeout=30s \
  crd/httproutes.gateway.networking.k8s.io crd/routes.route.openshift.io
kubectl apply -f deploy/rhoai/manifests/openshift/tenant-reconciler/admission.yaml

addon=deploy/rhoai/manifests/openshift/agent-reconciler
mkdir "$workspace/addon"
cp "$addon"/*.yaml "$addon/reconcile.py" "$workspace/addon"
cat > "$workspace/addon/settings.env" <<'ENV'
OCC_INSTALLATION_ID=ins_10000000-0000-4000-8000-000000000001
OCC_BROWSER_DOMAIN=agents.example.test
OCC_PREVIEW_DOMAIN=preview.example.test
OCC_PREVIEW_GATEWAY=oce-agent-gateways
OCC_PREVIEW_ENVOY_NAMESPACE=fixture-envoy
OCC_PREVIEW_ENVOY_SERVICE=occ-gateway-20ec97c41b82
OCC_PREVIEW_ENVOY_PORT=8444
ENV
kubectl apply -k "$workspace/addon"
kubectl -n fixture-envoy apply -f "$addon/preview-rbac.yaml"
kubectl -n openclaw-system create serviceaccount openclaw-enterprise-worker
# The fixture writes the same objects as a worker in this disposable cluster.
kubectl create clusterrolebinding oce-agent-fixture-worker \
  --clusterrole=cluster-admin --serviceaccount=openclaw-system:openclaw-enterprise-worker
# A self-signed Issuer exercises actual issuance and cleanup without public DNS.
kubectl apply -f - <<'YAML'
apiVersion: cert-manager.io/v1
kind: Issuer
metadata:
  name: occ-public-http01
  namespace: openclaw-system
spec:
  selfSigned: {}
YAML
kubectl -n openclaw-system rollout status deployment/oce-agent-reconciler --timeout=90s
python3 -B deploy/rhoai/tests/agent_reconciler_integration.py "$KUBECONFIG"
