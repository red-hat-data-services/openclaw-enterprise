"""Offline proof of the merged Installation shape; no cluster or registry access."""

import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

RHOAI = Path(__file__).resolve().parents[1]
REPOSITORY = RHOAI.parents[1]
CONTROLLER_IMAGE = "registry.example.test/oce/controller@sha256:" + "a" * 64
RUNTIME_IMAGE = "registry.example.test/oce/runtime@sha256:" + "b" * 64
OPENSHELL_SERVICE_IP = "10.128.0.10"

# Dispatches prepare-inputs' six discovery calls; anything else fails loudly.
OC_STUB = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["OC_TEST_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
arguments = sys.argv[1:]
if "infrastructure.config.openshift.io" in arguments:
    print("cluster-test")
elif "openclaw-postgres" in arguments:
    print(json.dumps({"items": [{"status": {"podIP": "10.128.0.5"}}]}))
elif "service" in arguments and "kubernetes" in arguments:
    print(json.dumps({"spec": {"clusterIP": "172.30.0.1"}}))
elif "endpointslices" in arguments:
    print(json.dumps({"items": [{
        "endpoints": [{"addresses": ["10.0.0.1", "10.0.0.2"]}],
        "ports": [{"protocol": "TCP", "port": 6443}],
    }]}))
elif "openshift-ingress" in arguments:
    print(json.dumps({"items": [{"status": {"podIP": "10.128.0.9"}}]}))
else:
    sys.exit("unexpected oc call: " + " ".join(arguments))
"""

# Synthetic stand-in for the pinned openshell-workspace 0.1.6 chart render.
# README section 4 renders this chart with `helm template openshell-workspace`
# and strips namespaces; the kinds and names below are the chart contract, so
# regenerate this fixture when the pinned chart changes.
WORKSPACE_RENDERED = """\
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: openshell-workspace-sandbox-ssh
  namespace: openclaw-workspace-template
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: openshell-sandbox
  namespace: openclaw-workspace-template
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: openshell-workspace-sandbox
  namespace: openclaw-workspace-template
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: openshell-workspace-sandbox
  namespace: openclaw-workspace-template
"""


class PrepareInputsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.inputs = self.directory / "inputs"
        self.inputs.mkdir()
        commands = self.directory / "commands"
        commands.mkdir()
        self.log = self.directory / "oc.jsonl"
        oc = commands / "oc"
        oc.write_text(OC_STUB)
        oc.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=str(commands) + os.pathsep + os.environ["PATH"],
            OCE_CHECKOUT=str(REPOSITORY),
            OCC_INPUT_DIRECTORY=str(self.inputs),
            OC_TEST_LOG=str(self.log),
            OCC_CONSOLE_HOST="console.apps.example.test",
            OCC_ADMIN_EMAIL="admin@example.test",
            CONTROLLER_IMAGE=CONTROLLER_IMAGE,
            RUNTIME_IMAGE=RUNTIME_IMAGE,
        )

    def run_command(self, *arguments, environment=None):
        return subprocess.run(
            arguments,
            env=environment or self.env,
            text=True,
            capture_output=True,
        )

    def prepare(self):
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertEqual(result.returncode, 0, result.stderr)

    def retain_installation(self, expression):
        """Seed a retained installation.yaml from the current template plus one edit."""
        shutil.copy(
            REPOSITORY / "deploy/examples/production/installation.yaml",
            self.inputs / "installation.yaml",
        )
        result = self.run_command(
            "yq", "-i", expression, str(self.inputs / "installation.yaml")
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_retained_installation_with_unknown_driver_refuses(self):
        # A retained Installation from another deployment or an older checkout
        # can carry driver selections the current release refuses. The refusal
        # must fire at load time of the retained file and name it, instead of
        # letting the much later README section 4 validation fail with an
        # error that does not point at the retained file as the cause. Like
        # the image refusal, it fires before any oc discovery runs.
        self.retain_installation(".drivers.retired_selection = {}")
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retired_selection", result.stderr)
        self.assertIn("installation.yaml", result.stderr)
        self.assertFalse(
            self.log.exists() and self.log.read_text(),
            "oc discovery ran before the retained-Installation refusal",
        )

    def test_retained_installation_with_unknown_backend_driver_refuses(self):
        # Backend driver members are a closed set per backend type; the same
        # refusal covers a retired member on an OpenShell backend.
        self.retain_installation(
            '.backend = [{"id": "openshell", "type": "openshell",'
            ' "drivers": {"sandbox": "openshell-sandbox", "retired_member": "x"}}]'
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retired_member", result.stderr)

    def test_retained_installation_with_unknown_second_backend_driver_refuses(self):
        # Backends coexist (docs/reference/backends.md), each with its own
        # driver members; a retired member on a non-first backend must be
        # refused too, not only one on backend[0]. The first entry is a valid
        # OpenShell backend, as the merged fragment produces.
        self.retain_installation(
            '.backend = [{"id": "openshell", "type": "openshell",'
            ' "drivers": {"sandbox": "openshell-sandbox"}}] |'
            ' .backend += [{"id": "second", "type": "chatgpt", '
            '"drivers": {"retired_second": "x"}}]'
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retired_second", result.stderr)

    def test_retained_installation_with_wrong_backend_type_member_refuses(self):
        # Member names are admitted per backend type: a ChatGPT-only member
        # on an OpenShell backend is refused even though the name itself is
        # a supported selection for its own type.
        self.retain_installation(
            '.backend = [{"id": "openshell", "type": "openshell",'
            ' "drivers": {"sandbox": "openshell-sandbox",'
            ' "service_account": "chatgpt-accounts"}}]'
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("service_account", result.stderr)

    def test_retained_installation_with_github_backend_passes(self):
        # A GitHub Backend selects the repo member (docs/reference/backends.md);
        # the per-type refusal must admit it.
        self.retain_installation(
            '.backend = [{"id": "gh", "type": "github",'
            ' "drivers": {"repo": "repository"}}]'
        )
        self.prepare()

    def test_retained_installation_with_merge_keys_refuses(self):
        # The controller's loader does not resolve YAML merge keys, so a
        # retained Installation using them carries an unsupported literal
        # option; the preflight must refuse it rather than pass it to the
        # later section 4 validation.
        (self.inputs / "installation.yaml").write_text(
            "shared: &shared\n  compute: {id: compute-kubernetes}\n"
            "drivers:\n  <<: *shared\nbackend: []\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("<<", result.stderr)

    def test_retained_installation_with_shared_nodes_refuses(self):
        # A shared YAML node is refused with a remedy instead of resolved:
        # resolving it faithfully needs the controller's own loader, and a
        # wrong resolution would silently pass files the controller
        # refuses. The refusal must name both levels.
        (self.inputs / "installation.yaml").write_text(
            "shared: &shared\n  compute: {id: compute-kubernetes}\n"
            "members: &members\n  sandbox: openshell-sandbox\n"
            "drivers: *shared\nbackend:\n  - type: openshell\n"
            "    drivers: *members\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("drivers uses a shared YAML node", result.stderr)
        self.assertIn("backend[0].drivers uses a shared YAML node", result.stderr)

    def test_retained_installation_with_merge_beside_shared_node_refuses(self):
        # A merge key in one backend must stay visible even when another
        # backend shares its drivers through an alias: both refusals fire.
        (self.inputs / "installation.yaml").write_text(
            "empty: &empty {}\n"
            "members: &members\n  sandbox: openshell-sandbox\n"
            "drivers:\n  compute: {id: compute-kubernetes}\n"
            "backend:\n"
            "  - type: openshell\n"
            "    drivers:\n"
            "      <<: *empty\n"
            "      sandbox: openshell-sandbox\n"
            "  - type: github\n"
            "    drivers: *members\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend[0].<<", result.stderr)
        self.assertIn("backend[1].drivers uses a shared YAML node", result.stderr)

    def test_retained_installation_with_wrong_typed_fields_refuses(self):
        # Wrong-typed fields are named, not defaulted away: yq's //
        # alternative would treat false like a missing field and pass a
        # file the controller refuses.
        (self.inputs / "installation.yaml").write_text(
            "drivers: false\nbackend: false\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("drivers is not a mapping", result.stderr)
        self.assertIn("backend is not a list", result.stderr)

    def test_backend_type_collection_refuses_cleanly(self):
        # A collection-valued type must hit the named refusal, not a jq
        # indexing crash: jq's index() does subsequence matching.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n  compute: {id: compute-kubernetes}\n"
            "backend:\n  - type: [openshell]\n"
            "    drivers: {sandbox: openshell-sandbox}\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend[0] type must be one of", result.stderr)

    def test_collection_valued_driver_key_does_not_leak(self):
        # A collection-valued key's contents can hold anything an operator
        # pasted into the file; the refusal names the place, never the
        # contents.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n  compute: {id: compute-kubernetes}\n"
            "backend:\n  - type: openshell\n"
            "    drivers:\n"
            "      ? [secret-a, secret-b]\n"
            "      : value\n"
            "      sandbox: openshell-sandbox\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend[0].drivers contains non-string keys", result.stderr)
        self.assertNotIn("secret-a", result.stderr)

    def test_tagged_collection_key_does_not_leak(self):
        # An explicitly string-tagged sequence key must be counted as a
        # non-string key, not admitted by its tag and echoed by the
        # encoder or the diagnostic.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n"
            "  compute: {id: compute-kubernetes}\n"
            "  ? !!str [top-secret-marker]\n"
            "  : {}\n"
            "backend:\n"
            "  - type: openshell\n"
            "    drivers: {sandbox: openshell-sandbox}\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-string keys", result.stderr)
        self.assertNotIn("top-secret-marker", result.stderr)

    def test_scalar_alias_for_type_reports_shared_node(self):
        # A backend type shared through a scalar alias is refused with the
        # shared-YAML-node remedy, not a misleading type message: the
        # preflight does not resolve shared nodes anywhere.
        (self.inputs / "installation.yaml").write_text(
            "kind: &kind openshell\n"
            "drivers:\n  compute: {id: compute-kubernetes}\n"
            "backend:\n  - type: *kind\n"
            "    drivers: {sandbox: openshell-sandbox}\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend[0].type uses a shared YAML node", result.stderr)

    def test_aliased_key_reports_shared_node(self):
        # A driver key shared through an alias is refused as a shared YAML
        # node key, never silently miscounted or resolved.
        (self.inputs / "installation.yaml").write_text(
            "key: &key compute\n"
            "drivers:\n"
            "  ? *key\n"
            "  : {id: compute-kubernetes}\n"
            "backend: []\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("drivers contains shared YAML node keys", result.stderr)

    def test_non_string_key_does_not_hide_unsupported_keys(self):
        # Each key class is reported independently, so one non-string key
        # does not hide an unsupported string key in the same mapping, and
        # a control character inside a key cannot forge a diagnostic line.
        # Keys are shown with reversible JSON escaping: distinct keys stay
        # distinct and the named key is findable in the file.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n  compute: {id: compute-kubernetes}\n"
            "backend:\n  - type: openshell\n"
            "    drivers:\n"
            "      sandbox: openshell-sandbox\n"
            "      123: y\n"
            "      retired_member: y\n"
            '      "forged\\nextra diagnostic": y\n'
            '      "retired\\nmember": y\n'
            '      "retired member": y\n'
        )
        result = self.run_command(
            str(RHOAI / "scripts/prepare-inputs"),
            "bootstrap",
            environment=dict(self.env, BASHOPTS="xpg_echo"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend[0].drivers contains non-string keys", result.stderr)
        self.assertIn("backend[0].retired_member", result.stderr)
        self.assertIn("backend[0].forged\\nextra diagnostic", result.stderr)
        self.assertIn("backend[0].retired\\nmember", result.stderr)
        self.assertIn("backend[0].retired member", result.stderr)
        self.assertNotIn("forged\nextra", result.stderr)

    def test_c1_control_in_key_is_escaped(self):
        # jq tojson leaves the C1 control range raw; the diagnostic must
        # escape it visibly so it cannot split a diagnostic line.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n"
            "  compute: {id: compute-kubernetes}\n"
            '  "forged\\u0085extra diagnostic": {}\n'
            "backend: []\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("forged\\u0085extra diagnostic", result.stderr)
        self.assertNotIn("forgedextra", result.stderr)

    def test_retained_installation_with_empty_driver_key_refuses(self):
        # An empty driver key is refused by the controller's closed-set
        # validation; the refusal must count entries structurally, not
        # test a joined string for emptiness.
        (self.inputs / "installation.yaml").write_text('drivers: {"": {}}\n')
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("(empty)", result.stderr)

    def test_retained_installation_with_non_string_driver_key_refuses(self):
        # A non-string driver key is refused with a controlled diagnostic,
        # not a parser crash, and is never serialized: its value can fail
        # the encoder and echo the file's contents.
        (self.inputs / "installation.yaml").write_text("drivers: {123: {}}\n")
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-string keys", result.stderr)

    def test_tagged_scalars_do_not_leak_through_the_encoder(self):
        # A tagged scalar whose value fails its tag's parse (a pasted
        # credential with an !!int or !!float tag) must never reach the
        # JSON encoder, whose error echoes the value.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n"
            "  compute: {id: c}\n"
            "  ? !!int \"secret-member\"\n"
            "  : {}\n"
            "backend:\n"
            "  - type: !!float \"private-marker\"\n"
            "    drivers: {sandbox: openshell-sandbox}\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-string keys", result.stderr)
        self.assertIn("backend[0] type must be one of", result.stderr)
        self.assertNotIn("secret-member", result.stderr)
        self.assertNotIn("private-marker", result.stderr)

    def test_malformed_retained_installation_does_not_leak_values(self):
        # The parse failure names the line and the reason, never the source
        # text, which can hold anything an operator pasted into the file.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n  password: hunter2-marker\n  broken: [unclosed\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("hunter2", result.stderr)

    def test_installation_replaced_during_refresh_is_not_checksummed(self):
        # The retained Installation is validated at load time; a file
        # replaced while discovery runs must not be checksummed as if it
        # had been checked.
        self.prepare()
        stub = self.directory / "commands" / "oc"
        stub.write_text(
            OC_STUB.replace(
                '    print("cluster-test")',
                "    with open("
                "os.path.join(os.environ['OCC_INPUT_DIRECTORY'],"
                " 'installation.yaml'), 'a') as changed:\n"
                "        changed.write('# replaced mid-run\\n')\n"
                "    print(\"cluster-test\")",
            )
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "refresh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed while prepare-inputs was running", result.stderr)
        stub.write_text(OC_STUB)

    def test_retained_installation_with_unknown_backend_type_refuses(self):
        # A backend whose type the controller does not recognize is refused
        # by its own validation; the preflight must not silently skip its
        # driver members. The refusal names the field and the accepted
        # types, never the supplied value, which could hold anything an
        # operator pasted into the file.
        self.retain_installation(
            '.backend = [{"id": "legacy", "type": "legacy",'
            ' "drivers": {"retired_member": "x"}}]'
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend[0] type must be one of", result.stderr)
        self.assertNotIn("legacy", result.stderr)

    def test_extraction_fails_loudly_on_an_unextracted_backend_type(self):
        # A controller revision that adds a backend type must not silently
        # produce an empty member allowlist for it; the extractor fails
        # loudly so its extraction is updated with the new type.
        fixture = self.directory / "fixture-checkout"
        (
            fixture / "apps/controller/src/composition"
        ).mkdir(parents=True)
        (fixture / "packages/occ/src").mkdir(parents=True)
        (
            fixture / "apps/controller/src/composition/installation-config.ts"
        ).write_text(
            (
                REPOSITORY
                / "apps/controller/src/composition/installation-config.ts"
            ).read_text()
        )
        backends = (REPOSITORY / "packages/occ/src/backends.ts").read_text()
        # Recognize a new type without adding a member extraction for it.
        patched = backends.replace(
            'candidate.type !== "chatgpt" &&',
            'candidate.type !== "chatgpt" &&\n'
            '    candidate.type !== "example" &&',
            1,
        )
        self.assertNotEqual(patched, backends, "fixture patched no type chain")
        (fixture / "packages/occ/src/backends.ts").write_text(patched)
        result = self.run_command(
            str(RHOAI / "scripts/extract-supported-drivers"), str(fixture)
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("update this extraction", result.stderr)

    def test_installation_restored_during_discovery_is_not_overwritten(self):
        # The template copy is deferred until after discovery; a retained
        # file restored while discovery runs is the operator's and must be
        # checked by a rerun, not overwritten with the template.
        stub = self.directory / "commands" / "oc"
        restored = "occ:\n  cluster: operator-restored\n"
        # The base stub dispatches discovery calls; this one also writes the
        # restored file when the first discovery call runs.
        stub.write_text(
            OC_STUB.replace(
                '    print("cluster-test")',
                "    with open("
                "os.path.join(os.environ['OCC_INPUT_DIRECTORY'],"
                " 'installation.yaml'), 'w') as appeared:\n"
                f"        appeared.write({restored!r})\n"
                "    print(\"cluster-test\")",
            )
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("appeared in the input directory", result.stderr)
        self.assertEqual(
            (self.inputs / "installation.yaml").read_text(),
            restored,
            "the template copy overwrote a file restored during discovery",
        )
        self.assertFalse(
            (self.inputs / "values.yaml").exists(),
            "the abort left partial inputs behind",
        )
        stub.write_text(OC_STUB)

    def test_installation_restored_between_staging_and_link_survives(self):
        # The template is staged under a private name and linked into place
        # only when the destination is absent; an operator restore landing
        # immediately before the link must survive, which a plain
        # check-then-install window could not guarantee.
        link = self.directory / "commands" / "ln"
        link.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "# The operator's restore lands right before the real link.\n"
            "with open(os.path.join(os.environ['OCC_INPUT_DIRECTORY'],"
            " 'installation.yaml'), 'w') as appeared:\n"
            "    appeared.write('occ:\\n  cluster: operator-restored\\n')\n"
            "os.execv('/usr/bin/ln', ['ln'] + sys.argv[1:])\n"
        )
        link.chmod(0o700)
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("appeared in the input directory", result.stderr)
        self.assertEqual(
            (self.inputs / "installation.yaml").read_text(),
            "occ:\n  cluster: operator-restored\n",
            "the link overwrote a file restored after staging",
        )
        self.assertFalse(
            (self.inputs / "values.yaml").exists(),
            "the abort left partial inputs behind",
        )

    def test_extraction_fails_loudly_on_a_hyphenated_unextracted_type(self):
        # A hyphenated backend type literal must not silently fall out of
        # the type-chain extraction: the guard names it, so the extraction
        # is updated with the new type instead of refusing valid files.
        fixture = self.directory / "fixture-checkout"
        (
            fixture / "apps/controller/src/composition"
        ).mkdir(parents=True)
        (fixture / "packages/occ/src").mkdir(parents=True)
        (
            fixture / "apps/controller/src/composition/installation-config.ts"
        ).write_text(
            (
                REPOSITORY
                / "apps/controller/src/composition/installation-config.ts"
            ).read_text()
        )
        backends = (REPOSITORY / "packages/occ/src/backends.ts").read_text()
        patched = backends.replace(
            'candidate.type !== "openshell"\n  ) {',
            'candidate.type !== "openshell" &&\n'
            '    candidate.type !== "new-provider"\n'
            '  ) {',
            1,
        )
        self.assertNotEqual(patched, backends, "fixture patched no type chain")
        (fixture / "packages/occ/src/backends.ts").write_text(patched)
        result = self.run_command(
            str(RHOAI / "scripts/extract-supported-drivers"), str(fixture)
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("new-provider", result.stderr)
        self.assertIn("update this extraction", result.stderr)

    def test_extraction_accepts_an_inline_member_guard(self):
        # The OpenShell member guard was inline on mainline for a month and
        # returns to that shape upstream; the chain extraction must read
        # both forms or prepare-inputs dies on a legitimate checkout.
        fixture = self.directory / "fixture-checkout"
        (
            fixture / "apps/controller/src/composition"
        ).mkdir(parents=True)
        (fixture / "packages/occ/src").mkdir(parents=True)
        (
            fixture / "apps/controller/src/composition/installation-config.ts"
        ).write_text(
            (
                REPOSITORY
                / "apps/controller/src/composition/installation-config.ts"
            ).read_text()
        )
        backends = (REPOSITORY / "packages/occ/src/backends.ts").read_text()
        multiline = """    if (
      key !== "sandbox" &&
      key !== "credential_gateway" &&
      key !== "credential_refresh" &&
      key !== "credential_proxy" &&
      key !== "token_service"
    ) {"""
        inline = (
            '    if (key !== "sandbox" && key !== "credential_gateway" && '
            'key !== "credential_refresh" && key !== "credential_proxy" && '
            'key !== "token_service") {'
        )
        patched = backends.replace(multiline, inline, 1)
        self.assertNotEqual(patched, backends, "fixture patched no guard")
        (fixture / "packages/occ/src/backends.ts").write_text(patched)
        result = self.run_command(
            str(RHOAI / "scripts/extract-supported-drivers"), str(fixture)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        extracted = json.loads(result.stdout)
        self.assertEqual(
            extracted["backends"]["openshell"],
            ["credential_proxy", "sandbox", "token_service"],
        )

    def test_extraction_excludes_a_bracket_accessed_retirement(self):
        # TypeScript dot notation cannot name a hyphenated member, so a
        # retirement of one can only appear as bracket access; it must
        # still leave the allowlist.
        fixture = self.directory / "fixture-checkout"
        (
            fixture / "apps/controller/src/composition"
        ).mkdir(parents=True)
        (fixture / "packages/occ/src").mkdir(parents=True)
        config = (
            REPOSITORY / "apps/controller/src/composition/installation-config.ts"
        ).read_text()
        retired_block = """      if (
        backend.drivers.credential_gateway !== undefined ||
        backend.drivers.credential_refresh !== undefined
      ) {"""
        patched_config = config.replace(
            retired_block,
            """      if (
        backend.drivers.credential_gateway !== undefined ||
        backend.drivers.credential_refresh !== undefined ||
        backend.drivers["legacy-token"] !== undefined
      ) {""",
            1,
        )
        self.assertNotEqual(
            patched_config, config, "fixture patched no retirement block"
        )
        (
            fixture / "apps/controller/src/composition/installation-config.ts"
        ).write_text(patched_config)
        backends = (REPOSITORY / "packages/occ/src/backends.ts").read_text()
        patched_backends = backends.replace(
            'key !== "sandbox" &&',
            'key !== "sandbox" &&\n      key !== "legacy-token" &&',
            1,
        )
        self.assertNotEqual(
            patched_backends, backends, "fixture patched no member chain"
        )
        (fixture / "packages/occ/src/backends.ts").write_text(patched_backends)
        result = self.run_command(
            str(RHOAI / "scripts/extract-supported-drivers"), str(fixture)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        extracted = json.loads(result.stdout)
        self.assertEqual(
            extracted["backends"]["openshell"],
            ["credential_proxy", "sandbox", "token_service"],
        )

    def test_extraction_reads_every_clause_of_a_member_guard(self):
        # A second clause in a per-type member guard must be read, not
        # silently dropped: the guard is consumed whole or the extraction
        # fails loudly.
        fixture = self.directory / "fixture-checkout"
        (
            fixture / "apps/controller/src/composition"
        ).mkdir(parents=True)
        (fixture / "packages/occ/src").mkdir(parents=True)
        (
            fixture / "apps/controller/src/composition/installation-config.ts"
        ).write_text(
            (
                REPOSITORY
                / "apps/controller/src/composition/installation-config.ts"
            ).read_text()
        )
        backends = (REPOSITORY / "packages/occ/src/backends.ts").read_text()
        patched = backends.replace(
            'if (key !== "repo") {',
            'if (key !== "repo" && key !== "audit") {',
            1,
        )
        self.assertNotEqual(patched, backends, "fixture patched no guard")
        (fixture / "packages/occ/src/backends.ts").write_text(patched)
        result = self.run_command(
            str(RHOAI / "scripts/extract-supported-drivers"), str(fixture)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        extracted = json.loads(result.stdout)
        self.assertEqual(extracted["backends"]["github"], ["audit", "repo"])

    def test_valid_first_document_with_malformed_trailing_document_fails(self):
        # yq emits the first document's keys before failing on a malformed
        # trailing one; the extraction must stop there instead of feeding a
        # comparison that passes and leaves partial inputs behind.
        (self.inputs / "installation.yaml").write_text(
            "drivers:\n  compute: {id: compute-kubernetes}\n---\ndrivers: [unclosed\n"
        )
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("does not support", result.stderr)
        self.assertFalse(
            self.log.exists() and self.log.read_text(),
            "oc discovery ran before the parse refusal",
        )
        self.assertFalse(
            (self.inputs / "values.yaml").exists(),
            "a malformed retained Installation left partial inputs behind",
        )

    def test_refresh_refuses_drifted_retained_installation(self):
        # refresh keeps a retained Installation on purpose; when it drifted
        # away from the current template and fragment after its bootstrap,
        # the same refusal protects the address refresh before any discovery,
        # with a remedy that works in refresh mode.
        self.prepare()
        self.retain_installation(".drivers.retired_selection = {}")
        self.log.unlink()
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "refresh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retired_selection", result.stderr)
        self.assertIn("refresh does not regenerate it", result.stderr)
        self.assertFalse(
            self.log.exists() and self.log.read_text(),
            "oc discovery ran before the retained-Installation refusal",
        )

    def test_retained_installation_from_current_template_passes(self):
        # Retention itself stays supported: rerunning bootstrap with the
        # current template's Installation, as after a failed first run with
        # an operator edit, must keep working.
        self.retain_installation('.occ.cluster = "cluster-operator"')
        self.prepare()

    def test_retained_installation_with_fragment_keys_passes(self):
        # Every completed deployment's Installation carries the fragment's
        # driver keys (sandbox, token_service) on top of the template's, so
        # the compatibility check must admit them, not flag them as drift.
        self.retain_installation(
            '. *= load("'
            + str(RHOAI / "manifests/openshift/openshell-installation-fragment.yaml")
            + '")'
        )
        self.prepare()

    def test_retained_installation_with_product_selection_passes(self):
        # The controller supports optional selections the RHOAI template
        # omits: a ChatGPT Backend selects service_account at both levels
        # (docs/reference/backends.md). The refusal compares against the
        # controller's supported selections, so it must not fire here.
        self.retain_installation(
            '.drivers.service_account = '
            '{"id": "chatgpt-accounts", "configuration": {}} |'
            ' .backend += [{"id": "chatgpt", "type": "chatgpt",'
            ' "drivers": {"service_account": "chatgpt-accounts"}}]'
        )
        self.prepare()

    def test_malformed_retained_installation_fails_without_false_refusal(self):
        # A hand-edited retained Installation with a YAML error must fail on
        # the parse itself, not produce a drift refusal that names valid
        # selections from a shifted comparison.
        (self.inputs / "installation.yaml").write_text("drivers: [unclosed")
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("does not support", result.stderr)

    def test_failed_discovery_bootstrap_retry_derives_agent_domain(self):
        # A bootstrap that fails during oc discovery must not leave template
        # inputs behind: the rerun would treat their example settings as
        # operator-retained and skip deriving the agent domain from the
        # Console host.
        stub = self.directory / "commands" / "oc"
        stub.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n")
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "bootstrap")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(
            (self.inputs / "values.yaml").exists(),
            "a failed discovery left a template values.yaml behind",
        )
        self.assertFalse(
            (self.inputs / "installation.yaml").exists(),
            "a failed discovery left a template installation.yaml behind",
        )
        stub.write_text(OC_STUB)
        self.prepare()
        domain = self.run_command(
            "yq", ".agentNativeAdmin.domain", str(self.inputs / "values.yaml")
        )
        self.assertEqual(
            domain.stdout.strip(), "agents.apps.example.test", domain.stderr
        )

    def test_supported_driver_extraction_matches_the_controller(self):
        # The refusal derives its allowlists from the checkout's controller
        # sources through extract-supported-drivers; these pinned
        # expectations are the drift alarm; update them with the controller
        # change that moves them.
        result = self.run_command(
            str(RHOAI / "scripts/extract-supported-drivers"), str(REPOSITORY)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        extracted = json.loads(result.stdout)
        self.assertEqual(
            extracted["top_level"],
            [
                "compute",
                "configuration",
                "credential_proxy",
                "iam",
                "plugin",
                "sandbox",
                "secret",
                "service_account",
                "token_service",
            ],
        )
        self.assertEqual(
            extracted["backends"],
            {
                "openshell": ["credential_proxy", "sandbox", "token_service"],
                "github": ["repo"],
                "chatgpt": ["service_account"],
            },
        )
        self.assertEqual(extracted["types"], ["chatgpt", "github", "openshell"])

    def test_generated_kube_api_egress_records_discovery(self):
        # The generated policy must not keep the base manifest's instruction
        # to replace documentation-only values: prepare-inputs fills them with
        # discovered endpoints and ports, and says so.
        self.prepare()
        policy = (self.inputs / "control-plane-kube-api-egress.yaml").read_text()
        self.assertNotIn("documentation-only", policy)
        self.assertIn("prepare-inputs", policy)
        self.assertIn("10.0.0.1/32", policy)
        self.assertIn('"port": 6443', policy)

    def test_generated_inputs_label_discovered_fields(self):
        # The copied values and Installation must not keep their templates'
        # head instructions to replace example values: prepare-inputs fills
        # those fields, and README section 4 tells the operator to review
        # the generated files, where a stale replace instruction invites
        # editing fields that refresh silently overwrites.
        self.prepare()
        for name in ["values", "installation"]:
            content = (self.inputs / f"{name}.yaml").read_text()
            self.assertNotIn(
                "Replace example", content, f"{name}.yaml keeps a replace instruction"
            )
            self.assertIn("prepare-inputs", content)

    def test_refresh_succeeds_and_leaves_installation_bytes_stable(self):
        # A refresh must succeed on a healthy deployment and leave
        # installation.yaml byte-for-byte unchanged: the recorded checksum
        # feeds the chart's rollout annotation, so a rewrite that re-records
        # it would mask an Installation change as a routine address refresh.
        self.prepare()
        original = (self.inputs / "installation.yaml").read_bytes()
        original_digest = hashlib.sha256(original).hexdigest()
        result = self.run_command(str(RHOAI / "scripts/prepare-inputs"), "refresh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.inputs / "installation.yaml").read_bytes(),
            original,
            "refresh rewrote installation.yaml",
        )
        for name in ["values", "installation"]:
            self.assertIn(
                "prepare-inputs", (self.inputs / f"{name}.yaml").read_text()
            )
        recorded = self.run_command(
            "yq", ".controlPlane.installationChecksum", str(self.inputs / "values.yaml")
        )
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(recorded.stdout.strip(), original_digest)

    def test_tag_only_image_refuses_before_discovery(self):
        # A mutable tag must never reach the Helm values or the Installation:
        # the refusal has to fire before any oc discovery runs, so the stub's
        # call log stays empty.
        mutable = "registry.example.test/oce/controller:latest"
        result = self.run_command(
            str(RHOAI / "scripts/prepare-inputs"),
            "bootstrap",
            environment=dict(self.env, CONTROLLER_IMAGE=mutable),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CONTROLLER_IMAGE", result.stderr)
        self.assertFalse(
            self.log.exists() and self.log.read_text(),
            "oc discovery ran before the image refusal",
        )

    def merge_fragment(self):
        """Apply the README section 4 merge steps to the bootstrap Installation."""
        rendered = self.inputs / "openshell-workspace-rendered.yaml"
        rendered.write_text(WORKSPACE_RENDERED)
        resources = self.inputs / "openshell-workspace-resources.json"
        result = self.run_command(
            "yq", "eval-all", "-o=json", "-I=0",
            "[.] | del(.[].metadata.namespace)", str(rendered),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        resources.write_text(result.stdout)
        environment = dict(
            self.env,
            OPEN_SHELL_FRAGMENT=str(
                RHOAI / "manifests/openshift/openshell-installation-fragment.yaml"
            ),
            OPEN_SHELL_WORKSPACE_RESOURCES=str(resources),
            OPENSHELL_SERVICE_IP=OPENSHELL_SERVICE_IP,
        )
        for expression in [
            ". *= load(strenv(OPEN_SHELL_FRAGMENT))",
            ".drivers.compute.configuration.network.providerHarness.address = "
            "strenv(OPENSHELL_SERVICE_IP) | "
            ".drivers.sandbox.configuration.gateway.operatorWorkspaceResources = "
            "load(strenv(OPEN_SHELL_WORKSPACE_RESOURCES))",
        ]:
            result = self.run_command(
                "yq", "-i", expression, str(self.inputs / "installation.yaml"),
                environment=environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        return resources

    def installation(self):
        result = self.run_command(
            "yq", "-o=json", str(self.inputs / "installation.yaml")
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_merged_installation_selects_default_gateway_profile(self):
        self.prepare()
        self.merge_fragment()
        installation = self.installation()
        self.assertEqual(
            installation["backend"][0]["drivers"], {"sandbox": "openshell-sandbox"}
        )
        # The retired credential-gateway driver must not return. The backend
        # admits only the sandbox driver above, and the merged Installation
        # defines no driver block beyond the production set; the release
        # loader refuses a reintroduced selection, so drift also fails at
        # load time. Assert the exact key set instead of naming the retired
        # term, which must stay out of deploy/rhoai entirely.
        self.assertEqual(
            set(installation["drivers"]),
            {
                "plugin",
                "configuration",
                "iam",
                "compute",
                "secret",
                "sandbox",
                "token_service",
            },
        )
        token_service = installation["drivers"]["token_service"]
        self.assertEqual(token_service["id"], "occ")
        self.assertEqual(token_service["configuration"], {})
        self.assertEqual(
            installation["drivers"]["compute"]["configuration"]["network"]
            ["providerHarness"]["address"],
            OPENSHELL_SERVICE_IP,
        )
        self.assertEqual(
            installation["sandboxNetworkPolicyCeiling"][0]["id"],
            "codex-model-egress",
        )

    def test_merged_installation_admits_source_control_egress_binaries(self):
        self.prepare()
        self.merge_fragment()
        policies = self.installation()["drivers"]["sandbox"]["configuration"][
            "policy"
        ]["networkPolicies"]
        source_control = [
            policy for policy in policies if policy["name"] == "source-control"
        ]
        self.assertEqual(len(source_control), 1)
        # gh and the git HTTP helpers carry the HTTPS Git and GitHub traffic
        # the sandbox admits; gh also resolves API operations against
        # api.github.com. The helpers live under /usr/lib/git-core on
        # Debian-based images and /usr/libexec/git-core on RPM-based runtimes,
        # and both locations are admitted, as the controller's own policy does.
        # Dropping any entry here silently removes egress for Agents.
        self.assertEqual(
            source_control[0]["binaries"],
            [
                {"path": "/usr/bin/git"},
                {"path": "/usr/local/bin/gh"},
                {"path": "/usr/lib/git-core/git-remote-http"},
                {"path": "/usr/lib/git-core/git-remote-https"},
                {"path": "/usr/libexec/git-core/git-remote-http"},
                {"path": "/usr/libexec/git-core/git-remote-https"},
            ],
        )
        self.assertEqual(
            [endpoint["host"] for endpoint in source_control[0]["endpoints"]],
            ["github.com", "api.github.com"],
        )

    def test_merged_installation_delegates_codex_model_egress(self):
        self.prepare()
        self.merge_fragment()
        ceiling = [
            entry for entry in self.installation()["sandboxNetworkPolicyCeiling"]
            if entry["id"] == "codex-model-egress"
        ]
        self.assertEqual(len(ceiling), 1)
        # The delegated ceiling must name the Codex binary the runtime image
        # ships. A version bump that skips this path leaves the per-Agent
        # model-egress addition unmatched and api.openai.com unreachable.
        dockerfile = (REPOSITORY / "deploy/runtime/Dockerfile").read_text()
        version = re.search(
            r"^ENV OPENAI_CODEX_VERSION=(\S+)$", dockerfile, re.MULTILINE
        )
        self.assertIsNotNone(
            version, "deploy/runtime/Dockerfile pins no OPENAI_CODEX_VERSION"
        )
        binary = (
            "/app/node_modules/openclaw/node_modules/.pnpm/"
            f"@openai+codex@{version.group(1)}-linux-x64/node_modules/@openai/codex/"
            "vendor/x86_64-unknown-linux-musl/bin/codex"
        )
        self.assertEqual(
            ceiling[0],
            {
                "id": "codex-model-egress",
                "binary": binary,
                "host": "api.openai.com",
                "ports": [{"from": 443, "to": 443}],
            },
        )
        # The agents guide tells operators to save this exact binary on the Agent.
        guide = (RHOAI / "manifests/agents/README.md").read_text()
        exported = re.search(
            r"^export CODEX_BINARY='([^']+)'$", guide, re.MULTILINE
        )
        self.assertIsNotNone(exported, "agents guide exports no CODEX_BINARY")
        self.assertEqual(exported.group(1), binary)
        # The controller's approved Codex binaries are a separate pin: deployment
        # admission intersects them with the ceiling and refuses anything else,
        # so the ceiling path must be an exact array member, not a substring.
        artifacts = (
            REPOSITORY
            / "apps/controller/src/drivers/sandbox/openshell-codex-artifacts.ts"
        ).read_text()
        block = re.search(
            r"OPEN_SHELL_CODEX_BINARIES = \[(.*?)\] as const", artifacts, re.DOTALL
        )
        self.assertIsNotNone(
            block, "controller pins no OPEN_SHELL_CODEX_BINARIES array"
        )
        approved = re.findall(r'"([^"]+)"', block.group(1))
        # A controller refactor that stops writing quoted paths inline (hoisted
        # constants, template literals) empties this extraction; fail with the
        # file to update rather than a bare membership error.
        self.assertTrue(
            approved,
            "extract no paths from OPEN_SHELL_CODEX_BINARIES; update this "
            "extraction for the current openshell-codex-artifacts.ts",
        )
        self.assertIn(binary, approved)

    def test_merged_installation_carries_no_credential_proxy(self):
        self.prepare()
        self.merge_fragment()
        # The plaintext HTTP token service replaces the credential proxy; a
        # reintroduced driver selection is refused by the release loader.
        for name in ["values", "installation"]:
            self.assertNotIn(
                "credential_proxy", (self.inputs / f"{name}.yaml").read_text()
            )

    def test_workspace_resources_keep_chart_identity_without_namespaces(self):
        self.prepare()
        resources = json.loads(self.merge_fragment().read_text())
        self.assertEqual(
            [
                (resource["apiVersion"], resource["kind"], resource["metadata"]["name"])
                for resource in resources
            ],
            [
                ("networking.k8s.io/v1", "NetworkPolicy",
                 "openshell-workspace-sandbox-ssh"),
                ("v1", "ServiceAccount", "openshell-sandbox"),
                ("rbac.authorization.k8s.io/v1", "Role",
                 "openshell-workspace-sandbox"),
                ("rbac.authorization.k8s.io/v1", "RoleBinding",
                 "openshell-workspace-sandbox"),
            ],
        )
        for resource in resources:
            self.assertNotIn("namespace", resource["metadata"])
        self.assertEqual(
            self.installation()["drivers"]["sandbox"]["configuration"]["gateway"]
            ["operatorWorkspaceResources"],
            resources,
        )

    def test_chart_renders_openshift_dns_peer_selector(self):
        helm = shutil.which("helm")
        if helm is None:
            # A silent skip would drop the null k8s-app guard in CI, where
            # nothing re-checks it; fail there so the lane stays honest.
            if os.environ.get("CI"):
                self.fail("helm is not on PATH; the chart render guard cannot run")
            self.skipTest("Install helm on PATH to render the chart's DNS peers.")
        self.prepare()
        result = self.run_command(
            helm, "template", "oce",
            str(REPOSITORY / "deploy/helm/openclaw-enterprise"),
            "--namespace", "openclaw-system",
            "-f", str(self.inputs / "values.yaml"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = self.directory / "rendered.yaml"
        rendered.write_text(result.stdout)
        result = self.run_command(
            "yq", "eval-all", "-o=json", "-I=0",
            '[select(.kind == "NetworkPolicy")]', str(rendered),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        selectors = [
            peer["podSelector"]["matchLabels"]
            for policy in json.loads(result.stdout)
            for rule in policy.get("spec", {}).get("egress") or []
            for peer in rule.get("to") or []
            if (peer.get("namespaceSelector") or {}).get("matchLabels", {}).get(
                "kubernetes.io/metadata.name"
            ) == "openshift-dns"
        ]
        self.assertTrue(selectors, "chart rendered no OpenShift DNS egress peers")
        # prepare-inputs deletes the chart's inherited k8s-app: kube-dns via the
        # null podLabels idiom; without it matchLabels ANDs in kube-dns and the
        # peers select no OpenShift DNS Pod.
        for selector in selectors:
            self.assertEqual(
                selector.get("dns.operator.openshift.io/daemonset-dns"), "default"
            )
            self.assertNotIn("k8s-app", selector)

    def test_image_pins_overlay_matches_gateway_values(self):
        # The dashboard and mTLS procedures pass openshell-image-pins.yaml over
        # a saved gateway values snapshot; the overlay must carry exactly the
        # three reviewed image references and nothing else, or it would pin an
        # image from the wrong repository or an unreviewed component. yq parses
        # the YAML: the documented workstation tools include no Python YAML
        # module.
        def images(path):
            rendered = subprocess.run(
                ["yq", "-o=json", ".", str(path)],
                check=True,
                capture_output=True,
                text=True,
            )
            return json.loads(rendered.stdout)

        values = images(RHOAI / "manifests/openshift/openshell-gateway-values.yaml")
        pins = images(RHOAI / "manifests/openshift/openshell-image-pins.yaml")
        self.assertEqual(sorted(pins), ["gateway", "sandboxRuntime", "supervisor"])
        for component in ("gateway", "sandboxRuntime", "supervisor"):
            self.assertEqual(values[component]["image"], pins[component]["image"])


if __name__ == "__main__":
    unittest.main()
