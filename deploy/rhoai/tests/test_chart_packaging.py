"""Offline proof of the OpenShell chart packaging helper; no cluster access."""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

RHOAI = Path(__file__).resolve().parents[1]
COMMIT = "87738c5489088065caed6e55fcd9b6f12e3665d0"
VERSION = "9.9.9"
CHART_MEMBER = f"openshell-{COMMIT}/deploy/helm/openshell/Chart.yaml"
CHART_DIRECTORY = f"openshell-{COMMIT}/deploy/helm/openshell"

CHART_YAML = """apiVersion: v2
name: {name}
description: Test fixture for the packaged gateway chart
type: application
version: {version}
appVersion: {app_version}
"""

# Copies the fixture source archive to curl's -o target; the fetch stays
# offline. TEST_CURL_FAILURE simulates an HTTP/network error instead.
CURL_STUB = """#!/usr/bin/env python3
import json, os, shutil, sys
with open(os.environ["TEST_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("TEST_CURL_FAILURE"):
    print(os.environ["TEST_CURL_FAILURE"], file=sys.stderr)
    sys.exit(22)
shutil.copyfile(os.environ["TEST_FIXTURE"],
                sys.argv[sys.argv.index("-o") + 1])
"""

# Derives the package name from the Chart.yaml in its argv, like the real helm,
# so the sed rewrite, the yq gate, and the script's path assertion all couple
# through the real extracted file.
HELM_STUB = """#!/usr/bin/env python3
import io, json, os, re, sys, tarfile
arguments = sys.argv[1:]
with open(os.environ["TEST_LOG"], "a") as log:
    log.write(json.dumps(arguments) + "\\n")
chart = os.path.join(arguments[arguments.index("package") + 1], "Chart.yaml")
chart_yaml = open(chart).read()
name = re.search(r"^name: (.+)$", chart_yaml, re.M).group(1).strip()
version = re.search(r"^version: (.+)$", chart_yaml, re.M).group(1).strip()
package = os.path.join(
    arguments[arguments.index("--destination") + 1], "%s-%s.tgz" % (name, version))
with tarfile.open(package, "w:gz") as archive:
    member = tarfile.TarInfo("%s/Chart.yaml" % name)
    member.size = len(chart_yaml.encode())
    archive.addfile(member, io.BytesIO(chart_yaml.encode()))
print("Packaged: " + package)
"""


class ChartPackagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.inputs = self.directory / "inputs"
        self.inputs.mkdir()
        commands = self.directory / "commands"
        commands.mkdir()
        self.log = self.directory / "stubs.jsonl"
        for name, stub in [("curl", CURL_STUB), ("helm", HELM_STUB)]:
            command = commands / name
            command.write_text(stub)
            command.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=str(commands) + os.pathsep + os.environ["PATH"],
            OCC_INPUT_DIRECTORY=str(self.inputs),
            TEST_LOG=str(self.log),
        )

    def source_archive(self, version="0.0.0", app_version='"0.0.0"', name="openshell"):
        """Build the pinned source archive and return its path and sha256."""
        archive = self.directory / f"openshell-{COMMIT}.tar.gz"
        chart = CHART_YAML.format(
            name=name, version=version, app_version=app_version).encode()
        with tarfile.open(archive, "w:gz") as bundle:
            member = tarfile.TarInfo(CHART_MEMBER)
            member.size = len(chart)
            bundle.addfile(member, io.BytesIO(chart))
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest()

    def package(self, **environment):
        for name, value in environment.items():
            if value is None:
                self.env.pop(name, None)
            else:
                self.env[name] = str(value)
        return subprocess.run(
            [str(RHOAI / "scripts/package-openshell-chart")],
            env=self.env, text=True, capture_output=True,
        )

    def stub_calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_packages_pinned_chart_and_replaces_stale_package(self):
        # A synthetic version catches any hardcoded 0.1.12 in the sed rewrite,
        # the yq gate, or the final path; the pre-seeded stale tgz proves the
        # package is removed before the fetch and rebuilt from the pins.
        archive, sha256 = self.source_archive()
        charts = self.inputs / "openshell-charts"
        charts.mkdir()
        (charts / f"openshell-{VERSION}.tgz").write_bytes(b"stale")
        result = self.package(
            OPENSHELL_CHART_COMMIT=COMMIT,
            OPENSHELL_CHART_SHA256=sha256,
            OPENSHELL_CHART_VERSION=VERSION,
            TEST_FIXTURE=archive,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        package = charts / f"openshell-{VERSION}.tgz"
        self.assertTrue(package.is_file())
        self.assertNotEqual(package.read_bytes(), b"stale")
        self.assertIn("Replacing the existing chart package", result.stdout)
        self.assertIn(str(package), result.stdout)
        self.assertIn("No cluster resources were changed", result.stdout)
        chart_directory = self.inputs / CHART_DIRECTORY
        chart = (chart_directory / "Chart.yaml").read_text()
        self.assertIn(f"version: {VERSION}", chart)
        self.assertIn(f'appVersion: "{VERSION}"', chart)
        with tarfile.open(package) as bundle:
            packaged = bundle.extractfile("openshell/Chart.yaml").read().decode()
        self.assertIn(f"version: {VERSION}", packaged)
        self.assertIn(f'appVersion: "{VERSION}"', packaged)
        calls = self.stub_calls()
        curl = next(call for call in calls if call[0] == "-fL")
        self.assertEqual(
            curl[1],
            f"https://github.com/opendatahub-io/openshell/archive/{COMMIT}.tar.gz",
        )
        helm = next(call for call in calls if call[0] == "package")
        self.assertEqual(helm[1], str(chart_directory))
        self.assertEqual(
            helm[helm.index("--destination") + 1], str(charts),
        )

    def test_outputs_are_owner_only(self):
        # umask 077 plus install -d -m 700 must leave the charts directory
        # 0700 and the fetched archive and packaged tgz 0600: nothing inside
        # the private input directory is readable by group or other.
        archive, sha256 = self.source_archive()
        result = self.package(**self.pins(archive, sha256))
        self.assertEqual(result.returncode, 0, result.stderr)
        charts = self.inputs / "openshell-charts"
        self.assertEqual(charts.stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            (self.inputs / f"openshell-{COMMIT}.tar.gz").stat().st_mode & 0o777,
            0o600)
        self.assertEqual(
            (charts / f"openshell-{VERSION}.tgz").stat().st_mode & 0o777, 0o600)

    def test_misnamed_helm_package_refuses(self):
        # Pre-0.1.9 upstream charts were named "helm-chart": sed and the yq
        # gate only rewrite and check the version, so helm exits 0 writing
        # helm-chart-9.9.9.tgz. The final path assertion must refuse it
        # instead of letting the helm upgrade step miss its package.
        archive, sha256 = self.source_archive(name="helm-chart")
        result = self.package(**self.pins(archive, sha256))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("helm package did not write the expected package",
                      result.stderr)
        charts = self.inputs / "openshell-charts"
        self.assertFalse((charts / f"openshell-{VERSION}.tgz").exists())
        self.assertTrue((charts / f"helm-chart-{VERSION}.tgz").is_file())

    def test_checksum_mismatch_leaves_no_package(self):
        # rm-before-fetch means a failed re-run leaves no tgz where the helm
        # upgrade step expects one; the stale package must be gone.
        archive, _ = self.source_archive()
        charts = self.inputs / "openshell-charts"
        charts.mkdir()
        stale = charts / f"openshell-{VERSION}.tgz"
        stale.write_bytes(b"stale")
        result = self.package(
            OPENSHELL_CHART_COMMIT=COMMIT,
            OPENSHELL_CHART_SHA256="f" * 64,
            OPENSHELL_CHART_VERSION=VERSION,
            TEST_FIXTURE=archive,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(stale.exists())

    def test_failed_fetch_leaves_no_package(self):
        # A 404 or network failure aborts before packaging; the rm-before-fetch
        # invariant means even a pre-seeded stale tgz cannot survive the run.
        archive, sha256 = self.source_archive()
        charts = self.inputs / "openshell-charts"
        charts.mkdir()
        stale = charts / f"openshell-{VERSION}.tgz"
        stale.write_bytes(b"stale")
        result = self.package(
            TEST_CURL_FAILURE="curl: (22) The requested URL returned error: 404",
            **self.pins(archive, sha256),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("404", result.stderr)
        self.assertFalse(stale.exists())
        self.assertTrue(any(call[0] == "-fL" for call in self.stub_calls()))
        self.assertFalse(any(call[0] == "package" for call in self.stub_calls()))

    def test_drifted_chart_format_refuses_without_packaging(self):
        # A source Chart.yaml the sed cannot rewrite must fail the real yq
        # gate before helm runs.
        archive, sha256 = self.source_archive(version="0.0.1")
        result = self.package(
            OPENSHELL_CHART_COMMIT=COMMIT,
            OPENSHELL_CHART_SHA256=sha256,
            OPENSHELL_CHART_VERSION=VERSION,
            TEST_FIXTURE=archive,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.inputs / "openshell-charts" / f"openshell-{VERSION}.tgz").exists())
        self.assertFalse(any(call[0] == "package" for call in self.stub_calls()))

    def pins(self, archive, sha256):
        return dict(
            OPENSHELL_CHART_COMMIT=COMMIT,
            OPENSHELL_CHART_SHA256=sha256,
            OPENSHELL_CHART_VERSION=VERSION,
            TEST_FIXTURE=archive,
        )

    def test_malformed_pins_refuse_before_any_fetch(self):
        archive, sha256 = self.source_archive()
        for name, value in [
            ("OPENSHELL_CHART_COMMIT", "main"),
            ("OPENSHELL_CHART_COMMIT", COMMIT[:39]),
            ("OPENSHELL_CHART_COMMIT", COMMIT.upper()),
            ("OPENSHELL_CHART_SHA256", "0" * 63),
            ("OPENSHELL_CHART_SHA256", sha256.upper()),
            ("OPENSHELL_CHART_VERSION", "0.1"),
            ("OPENSHELL_CHART_VERSION", "v0.1.12"),
            ("OPENSHELL_CHART_VERSION", "0.1.12-rc1"),
        ]:
            with self.subTest(pin=name, value=value):
                self.log.unlink(missing_ok=True)
                environment = self.pins(archive, sha256)
                environment[name] = value
                result = self.package(**environment)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)
                self.assertFalse(self.log.exists(),
                                 "a stub ran before the pin refusal")

    def test_missing_required_inputs_refuse(self):
        archive, sha256 = self.source_archive()
        for name in ["OCC_INPUT_DIRECTORY", "OPENSHELL_CHART_COMMIT",
                     "OPENSHELL_CHART_SHA256", "OPENSHELL_CHART_VERSION"]:
            with self.subTest(name=name):
                environment = self.pins(archive, sha256)
                environment[name] = None
                result = self.package(**environment)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Set", result.stderr)

    def test_input_directory_inside_profile_refuses(self):
        archive, sha256 = self.source_archive()
        result = self.package(
            OCC_INPUT_DIRECTORY=RHOAI / "manifests",
            OPENSHELL_CHART_COMMIT=COMMIT,
            OPENSHELL_CHART_SHA256=sha256,
            OPENSHELL_CHART_VERSION=VERSION,
            TEST_FIXTURE=archive,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the checkout", result.stderr)
        self.assertFalse(self.log.exists())

    def test_input_directory_inside_oce_checkout_refuses(self):
        archive, sha256 = self.source_archive()
        checkout = self.directory / "oce"
        (checkout / "inputs").mkdir(parents=True)
        result = self.package(
            OCC_INPUT_DIRECTORY=checkout / "inputs",
            OCE_CHECKOUT=checkout,
            OPENSHELL_CHART_COMMIT=COMMIT,
            OPENSHELL_CHART_SHA256=sha256,
            OPENSHELL_CHART_VERSION=VERSION,
            TEST_FIXTURE=archive,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the checkout", result.stderr)
        self.assertFalse(self.log.exists())

    def test_oce_checkout_outside_inputs_packages(self):
        # OCE_CHECKOUT set but not an ancestor of the input directory takes
        # the pass-through branch: the checkout is canonicalized and the run
        # proceeds to a successful package.
        archive, sha256 = self.source_archive()
        checkout = self.directory / "elsewhere"
        checkout.mkdir()
        result = self.package(
            OCE_CHECKOUT=checkout,
            **self.pins(archive, sha256),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        package = self.inputs / "openshell-charts" / f"openshell-{VERSION}.tgz"
        self.assertTrue(package.is_file())
        self.assertIn(str(package), result.stdout)


if __name__ == "__main__":
    unittest.main()
