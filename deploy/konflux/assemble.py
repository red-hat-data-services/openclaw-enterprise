#!/usr/bin/env python3
"""Assemble the Konflux images from the upstream recipes.

Each committed deploy/docker/Dockerfile.konflux.<image> under this repository is
generated from committed inputs:

    our ARG lines            <- deploy/konflux/bases/<image>.args
    recipe leading ARG lines <- the recipe, verbatim
    our base stages          <- deploy/konflux/bases/<image>.stages
    recipe from first FROM   <- the recipe, verbatim, after the recipe patches
    our tail stages          <- deploy/konflux/bases/<image>.tail

The recipe patches in deploy/konflux/recipe-patches/<image>/ carry the fork-only
content that used to live in a hand-ported Dockerfile. Each patch is a real git
patch applied to the recipe at its repository-relative path. This script applies
them in sorted filename order with `git apply`; a patch that no longer applies
fails with an error naming the patch. That is the stale-patch gate: an upstream
change near a patch context fails here instead of mid-build.

Two patches apply only when their source directory holds at least one *.patch:

    runtime/openclaw-fork-patches.patch <- deploy/konflux/openclaw-patches/*.patch
    controller/context-patches.patch    <- deploy/konflux/patches/*.patch

The Hummingbird digest values in the generated files are the source of truth.
MintMaker bumps the `ARG HI_*` lines in the committed output; on regeneration
this script reads the committed values back and substitutes them for the seeds
in the .args files, so a bump needs no other change.

Run from the repository root:

    python3 deploy/konflux/assemble.py                 # write both Dockerfiles
    python3 deploy/konflux/assemble.py --check          # exit 1 with a diff when stale
    python3 deploy/konflux/assemble.py oce-runtime      # write only one image
"""

import argparse
import difflib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

BASES = Path("deploy/konflux/bases")
PATCHES = Path("deploy/konflux/recipe-patches")
# Patch file name -> directory whose *.patch files gate it. Keys are unique
# across images: a patch is gated by its name wherever it appears.
CONDITIONAL_PATCHES = {
    "openclaw-fork-patches.patch": Path("deploy/konflux/openclaw-patches"),
    "context-patches.patch": Path("deploy/konflux/patches"),
}
# Image name -> (recipe, committed output, recipe-patches subdirectory).
IMAGES = {
    "oce-runtime": (
        Path("deploy/runtime/Dockerfile"),
        Path("deploy/docker/Dockerfile.konflux.oce-runtime"),
        "runtime",
    ),
    "oce-controller": (
        Path("Dockerfile"),
        Path("deploy/docker/Dockerfile.konflux.oce-controller"),
        "controller",
    ),
}
ARG_DIGEST = re.compile(r"^ARG (HI_[A-Z_]+)=(.+@sha256:[0-9a-f]{64})$")
# Dockerfile parser directives: `# key=value` before any instruction, with the
# key case-insensitive and whitespace tolerated around it.
DIRECTIVE = re.compile(r"^#\s*(?:syntax|escape|check)\s*=", re.IGNORECASE)


class AssemblyError(Exception):
    """A recipe patch does not apply, or a required input is missing."""


def conditional_patch_skipped(patch):
    """Whether a conditional patch's source directory is empty."""
    source = CONDITIONAL_PATCHES.get(patch.name)
    return source is not None and not any(source.glob("*.patch"))


def apply_patches(recipe_text, recipe_path, patch_dir):
    """Apply every patch in patch_dir to the recipe, in sorted filename order."""
    patches = sorted(patch_dir.glob("*.patch"), key=lambda patch: patch.name)
    if not patches:
        return recipe_text
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / recipe_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(recipe_text)
        for patch in patches:
            if conditional_patch_skipped(patch):
                continue
            result = subprocess.run(
                ["git", "apply", str(patch.resolve())],
                cwd=directory,
                capture_output=True,
                text=True,
            )
            if result.returncode:
                detail = result.stderr.strip() or result.stdout.strip()
                raise AssemblyError(f"{patch} no longer applies: {detail}")
            # Only the recipe reaches the output; anything else a patch touches
            # would apply cleanly and silently vanish.
            numstat = subprocess.run(
                ["git", "apply", "--numstat", str(patch.resolve())],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
            )
            touched = {
                line.split("\t")[-1] for line in numstat.stdout.splitlines() if line
            }
            if touched != {str(recipe_path)}:
                raise AssemblyError(
                    f"{patch} touches files other than {recipe_path}: {sorted(touched)}"
                )
        return target.read_text()


def split_recipe(text):
    """Split the recipe at its first FROM line into (leading lines, the rest)."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith("FROM "):
            return "".join(lines[:index]), "".join(lines[index:])
    raise AssemblyError("the recipe has no FROM line")


def round_trip_digests(args_text, committed_text):
    """Substitute the committed output's HI_ digest values for the .args seeds."""
    if committed_text is None:
        return args_text
    committed = {}
    for line in committed_text.splitlines():
        match = ARG_DIGEST.match(line)
        if match:
            committed[match.group(1)] = match.group(2)
    lines = []
    for line in args_text.splitlines(keepends=True):
        match = ARG_DIGEST.match(line.rstrip("\n"))
        if match:
            name, value = match.group(1), match.group(2)
            kept = committed.get(name)
            # MintMaker bumps only the digest. A seed whose registry, repository
            # or tag differs from the committed value is an intentional base
            # change and must land, not be overridden by the round trip.
            seed_ref = value.rsplit("@sha256:", 1)[0]
            if kept is not None and kept.rsplit("@sha256:", 1)[0] == seed_ref:
                line = f"ARG {name}={kept}\n"
        lines.append(line)
    return "".join(lines)


def render(image, committed_text=None):
    """Return the assembled content for image."""
    recipe_path, _, patch_name = IMAGES[image]
    recipe_text = Path(recipe_path).read_text()
    patched = apply_patches(recipe_text, recipe_path, PATCHES / patch_name)
    leading, body = split_recipe(patched)
    # A parser directive only works as the assembled file's first comment.
    # Placed after the fork's ARG lines, BuildKit would ignore it silently, so
    # reject it instead; hoist it if an upstream recipe ever carries one.
    # Docker resolves directive keys case-insensitively with whitespace
    # permitted around them.
    for line in leading.splitlines():
        if DIRECTIVE.match(line):
            raise AssemblyError(f"{recipe_path}: carries the parser directive {line!r}")
    args_text = (BASES / f"{image}.args").read_text()
    stages = (BASES / f"{image}.stages").read_text()
    tail = (BASES / f"{image}.tail").read_text()
    # A section without a trailing newline would glue into the next one,
    # changing an instruction in ways pure-text --check cannot gate.
    for text, source in (
        (args_text, BASES / f"{image}.args"),
        (stages, BASES / f"{image}.stages"),
        (tail, BASES / f"{image}.tail"),
        (body, Path(recipe_path)),
    ):
        if text and not text.endswith("\n"):
            raise AssemblyError(f"{source}: must end with a newline")
    args = round_trip_digests(args_text, committed_text)
    return args + leading + stages + body + tail


def output_path(image):
    return IMAGES[image][1]


def assemble(images, check):
    """Write or verify the outputs. Return True when everything matches."""
    ok = True
    for image in images:
        output = output_path(image)
        committed_text = output.read_text() if output.exists() else None
        rendered = render(image, committed_text)
        if not check:
            output.write_text(rendered)
            print(f"wrote {output}")
            continue
        if committed_text == rendered:
            print(f"{output}: up to date")
            continue
        ok = False
        before = (committed_text or "").splitlines(keepends=True)
        after = rendered.splitlines(keepends=True)
        sys.stdout.writelines(
            difflib.unified_diff(before, after, str(output), f"{output} (regenerated)")
        )
        print(f"ERROR: {output} is stale; run python3 deploy/konflux/assemble.py")
    return ok


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 with a diff when an output is stale",
    )
    # No argparse choices here: with nargs="*" it rejects the empty list on
    # Python 3.11 and older, before the default below can apply.
    parser.add_argument("images", nargs="*", help="default: all images")
    args = parser.parse_args(argv)
    unknown = [image for image in args.images if image not in IMAGES]
    if unknown:
        parser.error(f"unknown image: {', '.join(unknown)}")
    images = args.images or sorted(IMAGES)
    try:
        if not assemble(images, args.check):
            return 1
    except (AssemblyError, OSError) as error:
        print(f"ERROR: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
