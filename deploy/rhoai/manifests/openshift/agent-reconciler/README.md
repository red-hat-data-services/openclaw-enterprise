# Automate Agent Gateway and browser setup

An OpenShift cluster administrator can install this add-on so teammates can
deploy Agents in OCC-managed Namespaces without a per-Agent OpenShift step.
The add-on grants the Agent Gateway access to the existing
`oce-fixed-uid-1000` Security Context Constraint (SCC). For installations that
use per-Agent browser endpoints, it can also publish HTTPS for Agents that
enable browser access. It can also publish preview Routes after Envoy accepts
the Agent's sandbox HTTPRoute.

## Prepare the installation

- Complete the [OCE deployment guide](../../../README.md) and enable
  [automatic tenant preparation](../tenant-reconciler/README.md). Keep its
  Namespace ownership policy installed.
- To publish browser endpoints, complete [Enable the launcher](../../agents/native-admin.md#enable-the-launcher)
  and verify that `issuer/occ-public-http01` in `openclaw-system` is **Ready**.
  The router must serve the configured `agentNativeAdmin.domain`. An
  installation with wildcard ingress can leave per-Agent HTTPS disabled.
- For HTML previews, first configure the
  [public Envoy listener](../../../../../docs/guides/deploy/native-admin.md#enable-html-previews),
  DNS, and a TLS Secret that user browsers trust. Keep the preview domain
  outside the OCC session cookie domain. OpenShift forwards TLS for each exact
  Agent hostname to the public listener. The listener serves preview assets
  under Compute's method and header filters.

  Each Route uses the NetworkPolicy rules already in place for preview routing.
  Check that `gatewayRouting.public.ingressPeers` selects the OpenShift router
  pods that reach the public Envoy listener. The OCE preview policies must also
  allow Envoy to reach the Agent Gateway's sandbox port. With both connections
  allowed, enabling preview Routes needs no additional NetworkPolicy rules.
- Use the OpenShift cluster administrator context, `jq`, Python 3, and the
  [OCC CLI](../../../README.md#6-build-the-cli-and-sign-in) with Installation
  administrator access.

## Install the controller

Leave `OCC_BROWSER_DOMAIN` empty for SCC automation alone. For browser endpoints, set it to the exact
`agentNativeAdmin.domain` value from the OCC Helm configuration, without a
scheme, wildcard, or port. Run from the repository root.

```bash
(
  set -euo pipefail
  oc config current-context
  addon=deploy/rhoai/manifests/openshift/agent-reconciler
  private_addon=$(mktemp -d)
  trap 'rm -r "$private_addon"' EXIT

  cp "$addon"/*.yaml "$addon/reconcile.py" "$private_addon"
  oc apply -f "$addon/admission.yaml"
  deploy/rhoai/bin/occ installation deployment-inventory --output json > "$private_addon/inventory.json"
  objects=namespaces,serviceaccounts,deployments
  if [[ "${OCC_ENABLE_PREVIEW_ROUTES:-}" == 1 ]]; then
    objects="$objects,httproutes"
  fi
  oc get "$objects" -A -o json |
    jq '{items: [.items[] | {kind, metadata, status: (.status | {phase})}]}' > "$private_addon/workloads.json"
  installation=$(python3 "$addon/reconcile.py" --verify-existing \
    "$private_addon/workloads.json" "$private_addon/inventory.json")
  sed -e "s/^OCC_INSTALLATION_ID=.*/OCC_INSTALLATION_ID=$installation/" \
    -e "s/^OCC_BROWSER_DOMAIN=.*/OCC_BROWSER_DOMAIN=${OCC_BROWSER_DOMAIN:-}/" \
    "$addon/settings.env" > "$private_addon/settings.env"
  if [[ "${OCC_ENABLE_PREVIEW_ROUTES:-}" == 1 ]]; then
    deploy/rhoai/scripts/prepare-widget-preview --reconciler-settings \
      > "$private_addon/preview.env"
    preview_namespace=$(sed -n 's/^OCC_PREVIEW_ENVOY_NAMESPACE=//p' "$private_addon/preview.env")
    sed -i.bak '/^OCC_PREVIEW_/d' "$private_addon/settings.env"
    cat "$private_addon/preview.env" >> "$private_addon/settings.env"
    oc -n "$preview_namespace" apply -f "$addon/preview-rbac.yaml"
  fi

  oc apply --dry-run=server -k "$private_addon"
  oc apply -k "$private_addon"
  oc -n openclaw-system rollout status deployment/oce-agent-reconciler
)
```

If verification reports a Kubernetes object without a matching OCC Agent,
investigate who created it before enabling the controller. Kubernetes admission
reserves the Gateway workload names for the OCC worker.

## Verify a new Agent

1. In OCC, sign in as a regular user with permission to create an Agent in their
   prepared Namespace. Enable browser access on the Agent if the add-on
   publishes HTTPS. Deploy the Agent.
2. The Gateway Pod should start without an SCC admission failure. In the
   backing Namespace, check that the `oce-agent-scc-<service-account>`
   RoleBinding names only the Gateway ServiceAccount.
3. For browser access, check the matching `occ-agent-browser-*` Certificate
   and Route. Wait for the Certificate to be **Ready** and the Route to be
   **Admitted**. Select **Open Agent UI** or **Open chat** in OCC, according to
   the user's Agent grant.
4. For preview access, use a Dedicated Agent and check that its
   `gateway-*-sandbox` HTTPRoute is accepted on the public listener. Check
   that the matching `occ-agent-preview-*` OpenShift Route in the Envoy
   namespace is **Admitted**. Open an HTML preview from the Agent's chat and
   verify its iframe uses the preview hostname. Open the file from chat before
   probing the preview URL. The runtime can start the sandbox listener on
   that first request.

```bash
oc -n openclaw-system logs deployment/oce-agent-reconciler
oc -n openclaw-system get ingress,route,certificate
```

## Resource ownership and cleanup

The [reconciler](reconcile.py) watches ServiceAccounts and Deployments. It
checks their OCC ownership fields against the managed backing namespace.
A dedicated Gateway uses a `gateway-*` ServiceAccount and receives its SCC
grant as soon as the account appears. For an embedded Gateway, the Deployment
identifies which `agent-*` account it uses.

The Gateway's browser-delegation mount identifies browser-enabled Deployments.
The controller derives the exact hostname from the Installation, Namespace,
and Agent IDs using the
[OCC hostname rule](../../../../../apps/controller/src/gateway/native-admin-host.ts).
It creates the Ingress and Certificate in `openclaw-system`. OpenShift generates
the Route to the OCC API, and cert-manager issues and renews its certificate.
OCC checks the user's Agent grant. A manually configured Ingress that serves the root path
for the hostname takes precedence.

Kubernetes removes the SCC RoleBinding when the Gateway ServiceAccount is
deleted. The add-on removes its Ingress, Certificate, and TLS Secret after the
Agent's accounts are gone or a new Gateway Deployment disables browser access.
OpenShift removes the generated Route with its Ingress.

For previews, the controller also watches HTTPRoutes. It checks the current
generation's acceptance and resolved references on the configured public
listener, then creates a passthrough Route to the approved Envoy Service.
The optional Envoy namespace Role includes OpenShift’s `routes/custom-host`
create permission for the exact hostname. Admission checks the hostname
and target.
It removes the Routes it owns when the preview HTTPRoute or Gateway goes away.
An existing manual Route for the same hostname in the Envoy namespace takes
precedence. See the [preview reconciliation flow](../../../../../docs/flows/openshift-agent-preview.md)
for the ownership and cleanup checks.

To turn off preview publication, clear `OCC_PREVIEW_DOMAIN` while keeping
`OCC_PREVIEW_ENVOY_NAMESPACE` and the preview RBAC in place. Wait for the
controller to remove its preview Routes before removing the RBAC.

To pause reconciliation, scale the Deployment to zero replicas. The existing
browser endpoints continue to use their Routes and cert-manager certificates.
Restore one replica to resume reconciliation.
