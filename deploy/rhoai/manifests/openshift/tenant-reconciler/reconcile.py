import argparse
import hashlib
import json
import re
import ssl
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener


SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
GATEWAY_LABEL = "openclaw-enterprise.io/gateway"
TENANT_ID = re.compile(r"ns_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
ROLE_BINDINGS = (
    ("openclaw-enterprise-worker", "oce-openclaw-tenant-worker", "openclaw-enterprise-worker"),
    ("openclaw-enterprise-api-observer", "oce-openclaw-gateway-observer", "openclaw-enterprise-api"),
    ("openclaw-enterprise-api-secrets", "oce-openclaw-tenant-api", "openclaw-enterprise-api"),
    ("openclaw-enterprise-api-configuration", "oce-openclaw-tenant-configuration", "openclaw-enterprise-api"),
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Kubernetes:
    def __init__(self):
        self.token = (SERVICE_ACCOUNT / "token").read_text().strip()
        tls = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
        self.opener = build_opener(HTTPSHandler(context=tls), NoRedirect())

    def request(self, path, *, patch=None, media_type="application/merge-patch+json"):
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if patch is not None:
            headers["Content-Type"] = media_type
        request = Request(
            "https://kubernetes.default.svc" + path,
            headers=headers,
            method="PATCH" if patch is not None else "GET",
            data=json.dumps(patch).encode() if patch is not None else None,
        )
        with self.opener.open(request, timeout=10) as response:
            return json.load(response)

    def namespaces(self):
        query = {"labelSelector": "app.kubernetes.io/managed-by=openclaw-enterprise,openclaw.dev/namespace", "limit": 200}
        while True:
            response = self.request(f"/api/v1/namespaces?{urlencode(query)}")
            yield from response["items"]
            continuation = response["metadata"].get("continue")
            if not continuation:
                return
            query["continue"] = continuation


def is_eligible(namespace):
    metadata = namespace["metadata"]
    annotations = metadata.get("annotations", {})
    labels = metadata.get("labels", {})
    namespace_id = annotations.get("openclaw.dev/namespace-id", "")
    if not TENANT_ID.fullmatch(namespace_id):
        return False
    backing_name = "oce-" + hashlib.sha256(namespace_id.encode()).hexdigest()[:15]
    return (
        namespace.get("status", {}).get("phase") == "Active"
        and not metadata.get("deletionTimestamp")
        and "openclaw.dev/namespace-lifecycle" not in annotations
        and labels.get("app.kubernetes.io/managed-by") == "openclaw-enterprise"
        and labels.get("openclaw.dev/namespace") == namespace_id
        and metadata["name"] == backing_name
    )


def verify_existing(kubernetes_file, occ_file):
    namespaces = json.loads(Path(kubernetes_file).read_text())["items"]
    occ_namespaces = json.loads(Path(occ_file).read_text())
    managed_ids = {
        namespace["id"]
        for namespace in occ_namespaces
        if namespace.get("existingNamespace") is None and namespace["status"] != "deleting"
    }
    unverified = [
        namespace["metadata"]["name"]
        for namespace in namespaces
        if is_eligible(namespace)
        and namespace["metadata"]["annotations"]["openclaw.dev/namespace-id"] not in managed_ids
    ]
    if unverified:
        print("Could not verify these backing namespaces against OCC: " + ", ".join(sorted(unverified)))
        return 1
    print("Existing eligible backing namespaces match managed OCC Namespace IDs.")
    return 0


def reconcile(api, namespace, gateway_label):
    metadata = namespace["metadata"]
    name = metadata["name"]
    if metadata["labels"].get(GATEWAY_LABEL) != gateway_label:
        api.request(f"/api/v1/namespaces/{name}", patch={"metadata": {
            "resourceVersion": metadata["resourceVersion"], "labels": {GATEWAY_LABEL: gateway_label},
        }})
    endpoint = f"/apis/rbac.authorization.k8s.io/v1/namespaces/{name}/rolebindings"
    for binding, role, account in ROLE_BINDINGS:
        api.request(f"{endpoint}/{binding}?fieldManager=oce-tenant-reconciler", media_type="application/apply-patch+yaml", patch={
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": binding, "namespace": name},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role},
            "subjects": [{"kind": "ServiceAccount", "name": account, "namespace": "openclaw-system"}],
        })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-existing", nargs=2, metavar=("KUBERNETES_NAMESPACES", "OCC_NAMESPACES"))
    options = parser.parse_args()
    if options.verify_existing:
        return verify_existing(*options.verify_existing)

    api = Kubernetes()
    gateway = api.request("/apis/gateway.networking.k8s.io/v1/namespaces/openclaw-system/gateways/oce-agent-gateways")
    listener = next(listener for listener in gateway["spec"]["listeners"] if listener["name"] == "https")
    label = listener["allowedRoutes"]["namespaces"]["selector"]["matchLabels"][GATEWAY_LABEL]
    if not label:
        raise ValueError("The private Gateway is missing its routing label value")
    failed = False
    for namespace in api.namespaces():
        if not is_eligible(namespace):
            continue
        try:
            reconcile(api, namespace, label)
        except HTTPError as error:
            print(f"Could not prepare {namespace['metadata']['name']}: Kubernetes returned HTTP {error.code}.")
            failed = True
    return int(failed)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        print(f"Tenant reconciliation failed: {error}")
        raise SystemExit(1) from None
