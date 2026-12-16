---
created: "2026-12-15"
updated: "2026-12-15"
last_updated_session: "authoring-run/8ee02f64-9b75-4b49-a92b-40423cb277ad"
---

# Publish an Agent preview on OpenShift

## Overview

The optional OpenShift Agent reconciler publishes an exact-host Route for a
Dedicated Agent's preview. The OpenShift router forwards TLS to the existing
public Envoy listener. Compute owns the sandbox HTTPRoute and its policy.

## Entry Points

- Compute publishes the sandbox HTTPRoute after the Agent Gateway is ready.
  Source: `apps/controller/src/drivers/compute/kubernetes/index.ts:publishPublicGatewayRoutes`
- The OpenShift add-on observes workload and HTTPRoute changes with preview
  publication enabled.
  Source: `deploy/rhoai/manifests/openshift/agent-reconciler/reconcile.py:reconcile_previews`

## Flow

```mermaid
graph TD
  A["Compute publishes the sandbox HTTPRoute"] --> B{"Envoy accepts the current generation"}
  B -->|Yes| C["Publish the exact preview hostname"]
  B -->|No| D["Remove any Route owned by the add-on"]
  C --> E["OpenShift forwards TLS to public Envoy"]
```

## Execution Trace

### 1. Identify an accepted preview

`deploy/rhoai/manifests/openshift/agent-reconciler/reconcile.py:preview_hosts`

The reconciler checks OCC ownership on the tenant Namespace, the Agent
Gateway, and its sandbox HTTPRoute. It matches the preview hostname to the
Namespace and Agent IDs. The configured public listener must report
`Accepted` and `ResolvedRefs` for the HTTPRoute's current generation.

### 2. Publish or remove the external Route

`deploy/rhoai/manifests/openshift/agent-reconciler/reconcile.py:reconcile_previews`

The reconciler preserves manual Routes in the Envoy namespace. It creates a
TLS-passthrough Route to the configured public Service port when the hostname
is available. Kubernetes admission checks the Route's scope, hostname and
target. The reconciler deletes its Route if the preview or Gateway goes away
or Envoy withdraws acceptance. OpenShift and Envoy control request delivery
after publication.

## Debugging and Verification

- Inspect the Agent's sandbox HTTPRoute status and the matching
  `occ-agent-preview-*` Route in the Envoy namespace. Expect the OpenShift
  router to report `Admitted`.
- Open an HTML preview from authenticated Agent chat. Verify the browser
  loads the iframe on the preview origin. Check that the preview origin
  refuses OCC administration and Gateway RPCs.

## Related docs

- [OpenShift Agent reconciler](../../deploy/rhoai/manifests/openshift/agent-reconciler/README.md)
- [HTML preview setup](../guides/deploy/native-admin.md#enable-html-previews)

## Manual Notes

## Changelog

- 2026-12-15 12:20: Document exact-host preview reconciliation (authoring-run/8ee02f64-9b75-4b49-a92b-40423cb277ad - fa174b1a760fd2ee191e48720ac1d20c47e7fb4b)
