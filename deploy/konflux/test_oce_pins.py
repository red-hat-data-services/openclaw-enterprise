import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("oce_pins", HERE / "oce_pins.py")
pins = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pins)


def manifest(commit="a" * 40, sha256="b" * 64, timestamp="2026-10-23T16:16:05Z"):
    fields = f'"commit": "{commit}", "sourceArchiveSha256": "{sha256}"'
    return f'{{{fields}, "buildTimestamp": "{timestamp}"}}'


CONF = (
    "OCE_UPSTREAM_COMMIT=" + "c" * 40 + "\n"
    "OPENCLAW_COMMIT={commit}\n"
    "OPENCLAW_SOURCE_SHA256={sha256}\n"
    "OPENCLAW_BUILD_TIMESTAMP={timestamp}\n"
    "HUMMINGBIRD_RUNTIME_DEVTOOLS={devtools}\n"
)


class ManifestPinsTests(unittest.TestCase):
    def test_extracts_manifest_pins(self):
        found = pins.manifest_pins(manifest())
        self.assertEqual(found["OPENCLAW_COMMIT"], "a" * 40)
        self.assertEqual(found["OPENCLAW_SOURCE_SHA256"], "b" * 64)
        self.assertEqual(found["OPENCLAW_BUILD_TIMESTAMP"], "2026-10-23T16:16:05Z")

    def test_rejects_unexpected_keys(self):
        with self.assertRaises(pins.RecipeError):
            pins.manifest_pins('{"commit": "%s"}' % ("a" * 40))

    def test_rejects_extra_keys(self):
        with self.assertRaises(pins.RecipeError):
            pins.manifest_pins(manifest()[:-1] + ', "extra": 1}')

    def test_rejects_a_non_object(self):
        for body in ("[]", "42", "null"):
            with self.assertRaises(pins.RecipeError):
                pins.manifest_pins(body)

    def test_rejects_a_malformed_value(self):
        with self.assertRaises(pins.RecipeError):
            pins.manifest_pins(manifest(commit="not-a-commit"))

    def test_rejects_a_malformed_timestamp(self):
        with self.assertRaises(pins.RecipeError):
            pins.manifest_pins(manifest(timestamp="2026-10-23 16:16:05"))

    def test_rejects_an_impossible_timestamp(self):
        with self.assertRaises(pins.RecipeError):
            pins.manifest_pins(manifest(timestamp="2026-02-31T16:16:05Z"))

    def test_rejects_a_non_string_field(self):
        with self.assertRaises(pins.RecipeError):
            body = '{"commit": 42, "sourceArchiveSha256": "%s"'
            body += ', "buildTimestamp": "2026-10-23T16:16:05Z"}'
            pins.manifest_pins(body % ("b" * 64))

    def test_rejects_invalid_json(self):
        with self.assertRaises(pins.RecipeError):
            pins.manifest_pins("not json")


class ConfsTests(unittest.TestCase):
    """update() writes the manifest pins to both confs; --check verifies them."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        cwd = os.getcwd()
        os.chdir(self.directory.name)
        self.addCleanup(os.chdir, cwd)
        for conf in pins.CONFS:
            conf.parent.mkdir(parents=True, exist_ok=True)
        self.write_confs()
        manifest_path = Path(pins.SOURCE_MANIFEST)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(manifest())
        clients_path = Path(pins.ADDITIONAL_CLIENTS)
        clients_path.parent.mkdir(parents=True, exist_ok=True)
        clients_path.write_text("[]")

    def write_confs(self):
        stale = CONF.format(
            commit="0" * 40,
            sha256="0" * 64,
            timestamp="2020-01-01T00:00:00Z",
            devtools="stale",
        )
        pins.CONF.write_text(stale)
        # The controller build-args.conf carries no devtools key.
        pins.CONTROLLER_CONF.write_text(
            "\n".join(
                line
                for line in stale.splitlines()
                if not line.startswith(pins.DEVTOOLS_KEY + "=")
            )
            + "\n"
        )

    def test_update_writes_the_manifest_pins_to_both_confs(self):
        pins.update()
        for conf in pins.CONFS:
            content = conf.read_text()
            self.assertEqual(pins.get_value(content, "OPENCLAW_COMMIT"), "a" * 40)
            self.assertEqual(
                pins.get_value(content, "OPENCLAW_SOURCE_SHA256"), "b" * 64
            )
            self.assertEqual(
                pins.get_value(content, "OPENCLAW_BUILD_TIMESTAMP"),
                "2026-10-23T16:16:05Z",
            )

    def test_update_writes_no_devtools_without_cargo(self):
        pins.update()
        content = pins.CONF.read_text()
        self.assertEqual(pins.get_value(content, pins.DEVTOOLS_KEY), "")
        controller = pins.CONTROLLER_CONF.read_text()
        self.assertIsNone(pins.get_value(controller, pins.DEVTOOLS_KEY))

    def test_update_writes_the_compiler_packages_when_cargo_is_selected(self):
        Path(pins.ADDITIONAL_CLIENTS).write_text('["/opt/devtools/bin/cargo"]')
        pins.update()
        content = pins.CONF.read_text()
        self.assertEqual(pins.get_value(content, pins.DEVTOOLS_KEY), "gcc glibc-devel")

    def test_devtools_rejects_a_non_list_selection(self):
        with self.assertRaises(pins.RecipeError):
            pins.devtools_value('{"cargo": true}')

    def test_check_fails_when_the_devtools_value_is_stale(self):
        pins.update()
        Path(pins.ADDITIONAL_CLIENTS).write_text('["/opt/devtools/bin/cargo"]')
        self.assertFalse(pins.check())

    def test_update_leaves_other_keys_alone(self):
        pins.update()
        for conf in pins.CONFS:
            self.assertEqual(
                pins.get_value(conf.read_text(), "OCE_UPSTREAM_COMMIT"), "c" * 40
            )

    def test_check_passes_when_the_confs_match(self):
        pins.update()
        self.assertTrue(pins.check())

    def test_check_fails_when_a_conf_is_stale(self):
        pins.update()
        stale = pins.CONTROLLER_CONF
        stale.write_text(stale.read_text().replace("a" * 40, "d" * 40))
        self.assertFalse(pins.check())

    def test_check_fails_when_a_pin_is_missing(self):
        pins.update()
        content = pins.CONF.read_text()
        kept = [
            line
            for line in content.splitlines()
            if not line.startswith("OPENCLAW_COMMIT=")
        ]
        pins.CONF.write_text("\n".join(kept) + "\n")
        self.assertFalse(pins.check())


if __name__ == "__main__":
    unittest.main()
