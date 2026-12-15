#!/usr/bin/env python3
"""Exercise the installed add-on and real admission with worker-shaped fixtures."""

import hashlib
import json
import subprocess
import sys
import time
from urllib.parse import urlparse

SYSTEM = "openclaw-system"
WORKER = f"system:serviceaccount:{SYSTEM}:openclaw-enterprise-worker"
ADDON = f"system:serviceaccount:{SYSTEM}:oce-agent-reconciler"
TENANT = "ns_20000000-0000-4000-8000-000000000001"
AGENT = "agt_30000000-0000-4000-8000-000000000001"
# Expected browser host from the OCC implementation for the installation fixture.
HOST_KEY = "57e69547c6a9f1c10c7d9e20f2e3c55f"
MANUAL_AGENT = "agt_30000000-0000-4000-8000-000000000002"
MANUAL_HOST_KEY = "d537e809c51b2276ce8a6c8ff549ec72"
ENVOY = "fixture-envoy"
PUBLIC_SERVICE = "occ-gateway-20ec97c41b82"
FIXTURE_PARENT = {
    "group": "gateway.networking.k8s.io",
    "kind": "Gateway",
    "namespace": SYSTEM,
    "name": "oce-agent-gateways",
    "sectionName": "public",
}


def identifier_hash(value, length):
    return hashlib.sha256(value.encode()).hexdigest()[:length]


NAMESPACE = "oce-" + identifier_hash(TENANT, 15)


def kubectl(*args, data=None, expect=None):
    result = subprocess.run(
        ["kubectl", "--kubeconfig", sys.argv[1], "--request-timeout=8s", *args],
        input=json.dumps(data) if data is not None else None,
        capture_output=True,
        text=True,
    )
    if expect:
        assert result.returncode != 0 and expect in result.stderr, result.stderr
    elif result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout


def apply(obj, *, worker=False):
    flags = ["--as", WORKER] if worker else []
    return kubectl(*flags, "apply", "-f", "-", data=obj)


def metadata(name, *, agent=None):
    fields = {
        "name": name,
        "labels": {
            "app.kubernetes.io/managed-by": "openclaw-enterprise",
            "openclaw.dev/namespace": TENANT,
        },
        "annotations": {"openclaw.dev/namespace-id": TENANT},
    }
    if agent:
        fields["namespace"] = NAMESPACE
        fields["labels"]["openclaw.dev/agent"] = agent
        fields["annotations"]["openclaw.dev/agent-id"] = agent
    return fields


def object_in_cluster(kind, namespace, name):
    response = kubectl(
        "-n", namespace, "get", kind, name, "--ignore-not-found", "-o", "json"
    )
    return json.loads(response) if response else None


def eventually(description, verify, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := verify():
            print(description, flush=True)
            return value
        time.sleep(0.5)
    raise AssertionError(description)


def create_gateway(agent, *, include_harness=False):
    suffix = identifier_hash(agent, 12)
    gateway = "gateway-" + suffix
    apply(
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": metadata(gateway, agent=agent),
        },
        worker=True,
    )
    if include_harness:
        apply(
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": metadata("agent-" + suffix, agent=agent),
            },
            worker=True,
        )
    return gateway


def deploy_gateway(agent, gateway):
    apply(
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": metadata(gateway, agent=agent),
            # The add-on consumes the Gateway's persisted workload metadata.
            # These fixtures do not start an Agent runtime.
            "spec": {
                "replicas": 0,
                "selector": {"matchLabels": {"fixture": gateway}},
                "template": {
                    "metadata": {"labels": {"fixture": gateway}},
                    "spec": {
                        "serviceAccountName": gateway,
                        "containers": [
                            {"name": "gateway", "image": "example.test/gateway"}
                        ],
                        "volumes": [
                            {
                                "name": "browser-delegation",
                                "secret": {"secretName": "browser-delegation-fixture"},
                            }
                        ],
                    },
                },
            },
        },
        worker=True,
    )


def create_preview(agent, gateway):
    name = f"{gateway}-sandbox"
    # This hostname follows the Compute contract, independent of the browser hostname.
    key = identifier_hash(f"{TENANT}/{agent}", 32)
    host = f"agent-{key}.preview.example.test"
    route = {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "HTTPRoute",
        "metadata": metadata(name, agent=agent),
        "spec": {"hostnames": [host], "parentRefs": [FIXTURE_PARENT]},
    }
    kubectl(
        "create",
        "--dry-run=server",
        "-f",
        "-",
        data=route,
        expect="OCC's worker owns the sandbox preview HTTPRoute",
    )
    apply(route, worker=True)
    return name, f"occ-agent-preview-{key}", host


def preview_status(name, accepted, *, stale=False):
    route = object_in_cluster("httproute", NAMESPACE, name)
    generation = route["metadata"]["generation"] - int(stale)
    parent = {
        "parentRef": FIXTURE_PARENT,
        "controllerName": "example.test/envoy",
        "conditions": [
            {"type": "Accepted", "status": accepted, "observedGeneration": generation},
            {
                "type": "ResolvedRefs",
                "status": "True",
                "observedGeneration": generation,
            },
        ],
    }
    kubectl(
        "-n",
        NAMESPACE,
        "patch",
        "httproute",
        name,
        "--subresource=status",
        "--type=merge",
        "-p",
        json.dumps({"status": {"parents": [parent]}}),
    )


def test_previews(gateway, manual_gateway):
    route, name, host = create_preview(AGENT, gateway)
    manual_route, managed_manual_name, manual_host = create_preview(
        MANUAL_AGENT, manual_gateway
    )
    manual = {
        "apiVersion": "route.openshift.io/v1",
        "kind": "Route",
        "metadata": {"namespace": ENVOY, "name": "fixture-manual-preview"},
        "spec": {
            "host": manual_host,
            "to": {"kind": "Service", "name": PUBLIC_SERVICE},
            "port": {"targetPort": 8444},
            "tls": {"termination": "passthrough"},
            "wildcardPolicy": "None",
        },
    }
    apply(manual)
    preview_status(manual_route, "True")
    preview_status(route, "True", stale=True)
    assert not object_in_cluster("route", ENVOY, name)
    preview_status(route, "True")
    created = eventually(
        "Accepted preview published as one exact TLS-passthrough Route",
        lambda: object_in_cluster("route", ENVOY, name),
    )
    assert created["spec"] == {**manual["spec"], "host": host}
    assert object_in_cluster("route", ENVOY, "fixture-manual-preview")
    assert not object_in_cluster("route", ENVOY, managed_manual_name)

    # Route writes remain constrained even when the caller is the reconciler.
    for changes in (
        {"wildcardPolicy": "Subdomain"},
        {"port": {"targetPort": 443}},
        {"to": {"kind": "Service", "name": "unrelated-service"}},
    ):
        wrong_key = "9" * 32
        wrong = {
            "apiVersion": created["apiVersion"],
            "kind": created["kind"],
            "metadata": {
                "namespace": ENVOY,
                "name": f"occ-agent-preview-{wrong_key}",
                "labels": created["metadata"]["labels"],
            },
            "spec": {
                **created["spec"],
                "host": f"agent-{wrong_key}.preview.example.test",
                **changes,
            },
        }
        kubectl(
            "--as",
            ADDON,
            "create",
            "--dry-run=server",
            "-f",
            "-",
            data=wrong,
            expect="Publish only an exact preview hostname",
        )
    kubectl(
        "--as",
        ADDON,
        "-n",
        ENVOY,
        "delete",
        "route",
        "fixture-manual-preview",
        "--dry-run=server",
        expect="Manage only the add-on's preview Routes",
    )

    preview_status(route, "True", stale=True)
    eventually(
        "Preview Route removed when HTTPRoute acceptance no longer matches its generation",
        lambda: not object_in_cluster("route", ENVOY, name),
    )
    preview_status(route, "True")
    eventually(
        "Preview Route restored when Envoy accepts the preview again",
        lambda: object_in_cluster("route", ENVOY, name),
    )
    return name


def main():
    address = kubectl(
        "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"
    )
    context = kubectl("config", "current-context").strip()
    assert (
        urlparse(address).hostname == "127.0.0.1"
        and context == "k3d-oce-agent-reconciler-check"
    )
    apply(
        {"apiVersion": "v1", "kind": "Namespace", "metadata": metadata(NAMESPACE)},
        worker=True,
    )

    kubectl(
        "-n",
        NAMESPACE,
        "create",
        "serviceaccount",
        "gateway-000000000000",
        "--dry-run=server",
        expect="OCC's worker owns the Gateway Deployment",
    )
    gateway = create_gateway(AGENT, include_harness=True)
    binding = eventually(
        "Dedicated Gateway SCC grant created before its Deployment exists",
        lambda: object_in_cluster("rolebinding", NAMESPACE, f"oce-agent-scc-{gateway}"),
    )
    account = object_in_cluster("serviceaccount", NAMESPACE, gateway)
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": gateway, "namespace": NAMESPACE}
    ]
    assert (
        binding["metadata"]["ownerReferences"][0]["uid"] == account["metadata"]["uid"]
    )

    # cert-manager may publish a challenge Ingress for this same hostname.
    # That path must coexist with the root Ingress to the OCC API.
    kubectl(
        "-n",
        SYSTEM,
        "create",
        "ingress",
        "cm-acme-http-solver-fixture",
        f"--rule=agent-{HOST_KEY}.agents.example.test/.well-known/acme-challenge/fixture=solver:8089",
    )
    deploy_gateway(AGENT, gateway)
    endpoint = "occ-agent-browser-" + HOST_KEY
    ingress = eventually(
        "OCC browser Ingress created",
        lambda: object_in_cluster("ingress", SYSTEM, endpoint),
    )
    (rule,) = ingress["spec"]["rules"]
    assert rule["host"] == f"agent-{HOST_KEY}.agents.example.test"
    assert rule["http"]["paths"][0]["backend"]["service"] == {
        "name": "openclaw-enterprise-api",
        "port": {"number": 8080},
    }
    kubectl(
        "-n",
        SYSTEM,
        "wait",
        "--for=condition=Ready",
        f"certificate/{endpoint}",
        "--timeout=30s",
    )
    # Even a valid generated name cannot publish to the wrong service.
    wrong_endpoint = "occ-agent-browser-" + "9" * 32
    wrong_host = "agent-" + "9" * 32 + ".agents.example.test"
    wrong_ingress = {
        "apiVersion": ingress["apiVersion"],
        "kind": ingress["kind"],
        "metadata": {
            "namespace": SYSTEM,
            "name": wrong_endpoint,
            "labels": ingress["metadata"]["labels"],
        },
        "spec": ingress["spec"],
    }
    wrong_ingress["spec"]["tls"] = [
        {"hosts": [wrong_host], "secretName": wrong_endpoint}
    ]
    rule["host"] = wrong_host
    rule["http"]["paths"][0]["backend"]["service"]["name"] = "fixture-other-backend"
    kubectl(
        "--as",
        ADDON,
        "create",
        "--dry-run=server",
        "-f",
        "-",
        data=wrong_ingress,
        expect="Publish only an exact Agent hostname to the OCC API",
    )
    assert object_in_cluster("secret", SYSTEM, endpoint)["type"] == "kubernetes.io/tls"
    harness = "agent-" + identifier_hash(AGENT, 12)
    assert not object_in_cluster("rolebinding", NAMESPACE, f"oce-agent-scc-{harness}")

    kubectl("-n", SYSTEM, "create", "secret", "generic", "fixture-sentinel")
    kubectl(
        "--as",
        ADDON,
        "-n",
        SYSTEM,
        "delete",
        "secret",
        "fixture-sentinel",
        "--dry-run=server",
        expect="Manage only the add-on's browser resources",
    )

    manual_gateway = create_gateway(MANUAL_AGENT)
    manual_host = f"agent-{MANUAL_HOST_KEY}.agents.example.test"
    kubectl(
        "-n",
        SYSTEM,
        "create",
        "ingress",
        "fixture-manual",
        f"--rule={manual_host}/*=openclaw-enterprise-api:8080",
    )
    deploy_gateway(MANUAL_AGENT, manual_gateway)
    preview = test_previews(gateway, manual_gateway)
    kubectl("--as", WORKER, "-n", NAMESPACE, "delete", "deployment", gateway)
    kubectl(
        "--as", WORKER, "-n", NAMESPACE, "delete", "serviceaccounts", gateway, harness
    )
    eventually(
        "Deleted Gateway's SCC grant removed by garbage collection",
        lambda: not object_in_cluster(
            "rolebinding", NAMESPACE, f"oce-agent-scc-{gateway}"
        ),
    )
    eventually(
        "Deleted Agent's Ingress, Certificate and TLS Secret cleaned up",
        lambda: all(
            not object_in_cluster(kind, SYSTEM, endpoint)
            for kind in ("ingress", "certificate", "secret")
        ),
    )
    eventually(
        "Deleted Gateway's managed preview Route removed",
        lambda: not object_in_cluster("route", ENVOY, preview),
    )
    assert object_in_cluster("ingress", SYSTEM, "fixture-manual")
    assert not object_in_cluster(
        "ingress", SYSTEM, "occ-agent-browser-" + MANUAL_HOST_KEY
    )
    assert not object_in_cluster(
        "certificate", SYSTEM, "occ-agent-browser-" + MANUAL_HOST_KEY
    )
    print("Existing manually configured browser endpoint preserved")


if __name__ == "__main__":
    main()
