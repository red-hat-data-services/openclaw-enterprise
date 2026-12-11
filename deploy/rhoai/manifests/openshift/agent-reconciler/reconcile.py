"""Reconcile OpenShift resources for OCC-owned Agent Gateways."""

import argparse
import hashlib
import json
import logging
import os
import re
import ssl
import threading
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

CREDENTIALS = Path("/var/run/secrets/kubernetes.io/serviceaccount")
SYSTEM = "openclaw-system"
MANAGER = "app.kubernetes.io/managed-by"
WORKER = "openclaw-enterprise"
CONTROLLER = "oce-agent-reconciler"
SELECTOR = f"{MANAGER}={WORKER},openclaw.dev/agent"
NAMESPACES = "/api/v1/namespaces"
SERVICE_ACCOUNTS = "/api/v1/serviceaccounts"
DEPLOYMENTS = "/apis/apps/v1/deployments"
INGRESSES = f"/apis/networking.k8s.io/v1/namespaces/{SYSTEM}/ingresses"
ROLE_BINDINGS = "/apis/rbac.authorization.k8s.io/v1/rolebindings"
CERTIFICATES = f"/apis/cert-manager.io/v1/namespaces/{SYSTEM}/certificates"
SECRETS = f"{NAMESPACES}/{SYSTEM}/secrets"
SCC_ROLE = "oce-fixed-uid-1000-agent-gateway"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
DOMAIN = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
)
LOG = logging.getLogger(CONTROLLER)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Kubernetes:
    def __init__(self):
        tls = ssl.create_default_context(cafile=CREDENTIALS / "ca.crt")
        self.client = build_opener(HTTPSHandler(context=tls), NoRedirects())

    def request(self, path, *, method="GET", body=None, timeout=10):
        headers = {
            "Authorization": f"Bearer {(CREDENTIALS / 'token').read_text().strip()}"
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = Request(
            "https://kubernetes.default.svc" + path, data, headers, method=method
        )
        return self.client.open(request, timeout=timeout)

    def list(self, path, selector=""):
        options = {"labelSelector": selector, "limit": 250}
        while True:
            with self.request(path + "?" + urlencode(options)) as response:
                page = json.load(response)
            yield from page["items"]
            continuation = page["metadata"].get("continue")
            if not continuation:
                break
            options["continue"] = continuation

    def create(self, path, obj):
        try:
            with self.request(path, method="POST", body=obj):
                LOG.info(
                    "Created %s %s/%s",
                    obj["kind"],
                    obj["metadata"]["namespace"],
                    obj["metadata"]["name"],
                )
        except HTTPError as error:
            if error.code != 409:
                raise

    def delete(self, path, name, uid=None):
        options = {"preconditions": {"uid": uid}} if uid else {}
        try:
            with self.request(f"{path}/{name}", method="DELETE", body=options):
                LOG.info("Deleted %s/%s", path, name)
                return True
        except HTTPError as error:
            if error.code == 404:
                return False
            raise

    def watch(self, path, wake):
        # A watch is a wake-up signal. Complete lists are the source of truth
        # after a disconnect, including for cleanup of resources already gone.
        options = {
            "watch": "true",
            "timeoutSeconds": 30,
            "labelSelector": SELECTOR,
            "resourceVersion": "0",
        }
        while True:
            try:
                with self.request(
                    path + "?" + urlencode(options), timeout=40
                ) as response:
                    for _ in response:
                        wake.set()
            except (OSError, URLError) as error:
                LOG.warning("Watch %s: %s", path, error)
                threading.Event().wait(2)


def digest(value, length):
    return hashlib.sha256(value.encode()).hexdigest()[:length]


def agent_host(installation, namespace_id, agent_id, domain):
    # Keep this in parity with apps/controller/src/gateway/native-admin-host.ts.
    identity = "\0".join((installation, namespace_id, agent_id))
    return f"agent-{digest(identity, 32)}.{domain}"


def tenant_id(namespace):
    metadata = namespace["metadata"]
    annotations = metadata.get("annotations", {})
    labels = metadata.get("labels", {})
    identity = annotations.get("openclaw.dev/namespace-id", "")
    if (
        namespace.get("status", {}).get("phase") == "Active"
        and not metadata.get("deletionTimestamp")
        and "openclaw.dev/namespace-lifecycle" not in annotations
        and labels.get(MANAGER) == WORKER
        and re.fullmatch(f"ns_{UUID}", identity)
        and labels.get("openclaw.dev/namespace") == identity
        and metadata["name"] == "oce-" + digest(identity, 15)
    ):
        return identity
    return None


def agent_identity(metadata, tenants):
    labels = metadata.get("labels", {})
    annotations = metadata.get("annotations", {})
    namespace_id = tenants.get(metadata["namespace"])
    agent_id = annotations.get("openclaw.dev/agent-id", "")
    if (
        namespace_id
        and not metadata.get("deletionTimestamp")
        and labels.get(MANAGER) == WORKER
        and re.fullmatch(f"agt_{UUID}", agent_id)
        and labels.get("openclaw.dev/agent") == agent_id
        and labels.get("openclaw.dev/namespace") == namespace_id
        and annotations.get("openclaw.dev/namespace-id") == namespace_id
    ):
        return (namespace_id, agent_id)
    return None


def gateway_accounts(api, tenants):
    accounts = {}
    for account in api.list(SERVICE_ACCOUNTS, SELECTOR):
        metadata = account["metadata"]
        identity = agent_identity(metadata, tenants)
        if identity and metadata["name"] in [
            prefix + digest(identity[1], 12) for prefix in ("gateway-", "agent-")
        ]:
            accounts[(metadata["namespace"], metadata["name"])] = (identity, metadata)
    return accounts


def gateway_deployments(api, tenants, accounts):
    for deployment in api.list(DEPLOYMENTS, SELECTOR):
        metadata = deployment["metadata"]
        identity = agent_identity(metadata, tenants)
        if not identity or metadata["name"] != "gateway-" + digest(identity[1], 12):
            continue
        pod = deployment["spec"]["template"]["spec"]
        key = (metadata["namespace"], pod.get("serviceAccountName"))
        if key in accounts and accounts[key][0] == identity:
            yield (
                key,
                any(
                    volume.get("name") == "browser-delegation"
                    and volume.get("secret", {})
                    .get("secretName", "")
                    .startswith("browser-delegation-")
                    for volume in pod.get("volumes", [])
                ),
            )


def resource(kind, version, namespace, name, **fields):
    return {
        "apiVersion": version,
        "kind": kind,
        "metadata": {
            "namespace": namespace,
            "name": name,
            "labels": {MANAGER: CONTROLLER},
        },
        **fields,
    }


def reconcile_scc(api, metadata):
    namespace = metadata["namespace"]
    account = metadata["name"]
    binding = resource(
        "RoleBinding",
        "rbac.authorization.k8s.io/v1",
        namespace,
        f"oce-agent-scc-{account}",
        subjects=[{"kind": "ServiceAccount", "name": account, "namespace": namespace}],
        roleRef={
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": SCC_ROLE,
        },
    )
    binding["metadata"]["ownerReferences"] = [
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "name": account,
            "uid": metadata["uid"],
        }
    ]
    api.create(
        f"/apis/rbac.authorization.k8s.io/v1/namespaces/{namespace}/rolebindings",
        binding,
    )


def publish(api, name, host, need_ingress, need_certificate):
    if need_ingress:
        ingress = resource(
            "Ingress",
            "networking.k8s.io/v1",
            SYSTEM,
            name,
            spec={
                "ingressClassName": "openshift-default",
                "tls": [{"hosts": [host], "secretName": name}],
                "rules": [
                    {
                        "host": host,
                        "http": {
                            "paths": [
                                {
                                    "path": "/",
                                    "pathType": "Prefix",
                                    "backend": {
                                        "service": {
                                            "name": "openclaw-enterprise-api",
                                            "port": {"number": 8080},
                                        }
                                    },
                                }
                            ]
                        },
                    }
                ],
            },
        )
        api.create(INGRESSES, ingress)
    if need_certificate:
        certificate = resource(
            "Certificate",
            "cert-manager.io/v1",
            SYSTEM,
            name,
            spec={
                "dnsNames": [host],
                "secretName": name,
                "issuerRef": {"name": "occ-public-http01", "kind": "Issuer"},
                "secretTemplate": {"labels": {MANAGER: CONTROLLER}},
            },
        )
        api.create(CERTIFICATES, certificate)


def reconcile_browser(api, domain, installation, accounts, deployments):
    ingresses = list(api.list(INGRESSES))
    owned = {
        obj["metadata"]["name"]: obj
        for obj in ingresses
        if obj["metadata"].get("labels", {}).get(MANAGER) == CONTROLLER
    }
    certificates = {
        obj["metadata"]["name"]: obj
        for obj in api.list(CERTIFICATES, f"{MANAGER}={CONTROLLER}")
    }
    manual_hosts = {
        rule.get("host")
        for obj in ingresses
        if obj["metadata"]["name"] not in owned
        for rule in obj["spec"].get("rules", [])
        # An HTTP-01 solver serves its challenge path on the same hostname.
        if any(
            path.get("path", "/") == "/"
            for path in rule.get("http", {}).get("paths", [])
        )
    }
    desired = set()
    browser_enabled = {
        accounts[key][0]: enabled for key, enabled in deployments.items()
    }
    for identity in {identity for identity, _ in accounts.values()}:
        host = agent_host(installation, *identity, domain)
        name = "occ-agent-browser-" + host.split(".")[0][6:]
        enabled = browser_enabled.get(identity)
        if host not in manual_hosts and (
            enabled or (enabled is None and name in owned)
        ):
            desired.add(name)
            publish(api, name, host, name not in owned, name not in certificates)
    for name in (owned.keys() | certificates.keys()) - desired:
        if name in certificates:
            # Keep the Ingress as a cleanup marker until the Certificate is gone.
            api.delete(CERTIFICATES, name, certificates[name]["metadata"]["uid"])
        elif name in owned:
            api.delete(SECRETS, name)
            api.delete(INGRESSES, name, owned[name]["metadata"]["uid"])


def reconcile(api, installation, domain):
    tenants = {
        obj["metadata"]["name"]: identity
        for obj in api.list(NAMESPACES, f"{MANAGER}={WORKER}")
        if (identity := tenant_id(obj))
    }
    accounts = gateway_accounts(api, tenants)
    deployments = dict(gateway_deployments(api, tenants, accounts))
    existing_grants = {
        (obj["metadata"]["namespace"], obj["metadata"]["name"])
        for obj in api.list(ROLE_BINDINGS, f"{MANAGER}={CONTROLLER}")
    }
    for key, (_, metadata) in accounts.items():
        grant = (key[0], "oce-agent-scc-" + key[1])
        if grant not in existing_grants and (
            key[1].startswith("gateway-") or key in deployments
        ):
            reconcile_scc(api, metadata)
    if domain:
        reconcile_browser(api, domain, installation, accounts, deployments)


def verify_existing(kubernetes_file, inventory_file):
    inventory = json.loads(Path(inventory_file).read_text())
    expected = {
        (namespace["id"], agent["id"])
        for namespace in inventory["namespaces"]
        for agent in namespace["agents"]
    }
    objects = json.loads(Path(kubernetes_file).read_text())["items"]
    tenants = {
        obj["metadata"]["name"]: identity
        for obj in objects
        if obj["kind"] == "Namespace" and (identity := tenant_id(obj))
    }
    for obj in objects:
        metadata = obj["metadata"]
        if metadata.get("namespace") not in tenants:
            continue
        if not re.fullmatch(r"(gateway|agent)-[0-9a-f]{12}", metadata["name"]):
            continue
        identity = agent_identity(metadata, tenants)
        if identity not in expected or not metadata["name"].endswith(
            digest(identity[1], 12)
        ):
            raise SystemExit(
                f"Unverified {obj['kind']} {metadata['namespace']}/{metadata['name']}"
            )
    print(inventory["installationId"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-existing", nargs=2, metavar=("KUBERNETES_JSON", "OCC_INVENTORY_JSON")
    )
    args = parser.parse_args()
    if args.verify_existing:
        verify_existing(*args.verify_existing)
        return
    logging.basicConfig(level=logging.INFO)
    installation = os.environ.get("OCC_INSTALLATION_ID", "")
    domain = os.environ.get("OCC_BROWSER_DOMAIN", "")
    if domain and (
        not DOMAIN.fullmatch(domain) or not re.fullmatch(f"ins_{UUID}", installation)
    ):
        raise SystemExit(
            "Browser access requires an OCC Installation ID and a valid OCC browser hostname suffix."
        )
    api = Kubernetes()
    wake = threading.Event()
    for path in (SERVICE_ACCOUNTS, DEPLOYMENTS):
        threading.Thread(target=api.watch, args=(path, wake), daemon=True).start()
    while True:
        wake.clear()
        try:
            reconcile(api, installation, domain)
        except (OSError, URLError) as error:
            LOG.error("Reconcile failed: %s", error)
        wake.wait(15)


if __name__ == "__main__":
    main()
