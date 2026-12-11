#!/usr/bin/env bash
# Prepare the same inputs as the controller PipelineRun in an empty directory.
set -euo pipefail

output=$(cd "${1:?pass an empty output directory}" && pwd)
[[ -z "$(ls -A "$output")" ]] || { echo "Prefetch output must be empty" >&2; exit 1; }
root=$(git rev-parse --show-toplevel)
config=deploy/konflux/oce-controller
engine=${CONTAINER_ENGINE:-podman}
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# Hermeto needs a writable Git source to derive VCS identity. A linked worktree's
# .git file points outside a container mount. Keep the original checkout intact.
git init -q "$scratch/source"
git -C "$scratch/source" fetch -q --depth=1 "$root" HEAD
git -C "$scratch/source" checkout -q --detach FETCH_HEAD
git -C "$scratch/source" remote add origin https://github.com/red-hat-data-services/openclaw-enterprise.git
for path in package.json pnpm-lock.yaml pnpm-workspace.yaml apps/controller/package.json \
    packages/{audit,contracts,iam,occ,utils}/package.json "$config"/{rpms.lock.yaml,artifacts.lock.yaml}; do
    cp "$root/$path" "$scratch/source/$path"
done

# Read the generated PipelineRun for its inputs and the centrally owned Task
# for its connected step. Point AIPCC_KONFLUX_DATA at a checkout for local changes.
task="$scratch/prefetch-controller-store.yaml"
if [[ -n "${AIPCC_KONFLUX_DATA:-}" ]]; then
    cp "$AIPCC_KONFLUX_DATA/tasks/prefetch-controller-store.yaml" "$task"
else
    gh api repos/red-hat-data-services/aipcc-konflux-data/contents/tasks/prefetch-controller-store.yaml \
        -H 'Accept: application/vnd.github.raw+json' > "$task"
fi
python3 - "$root/.tekton/base-image-oce-controller-on-push.yaml" "$task" "$scratch" <<'PY'
import sys
from pathlib import Path
import yaml

run, task, target = map(Path, sys.argv[1:])
params = yaml.safe_load(run.read_text())["spec"]["params"]
step = next(s for s in yaml.safe_load(task.read_text())["spec"]["steps"] if s["name"] == "prepare-store")
(target / "input.json").write_text(next(p["value"] for p in params if p["name"] == "prefetch-input"))
(target / "prepare.sh").write_text(step["script"])
(target / "image").write_text(step["image"])
PY

# Konflux injects local tarball URLs into its scratch copy. The native store
# producer and final build both consume the original clone artifact.
mkdir "$scratch/original"
cp "$scratch/source/pnpm-lock.yaml" "$scratch/original/"
hermeto=quay.io/konflux-ci/hermeto:0.65.1@sha256:ec67b5def27373dc30fe28a58cba42bf567f07c4fcdf534d217f26bd9463df79
"$engine" run --rm --entrypoint konflux-build-cli \
    -v "$scratch/source:/src:Z" -v "$output:/output:Z" "$hermeto" \
    prefetch-dependencies --mode strict --source-dir /src --output-dir /output \
    --output-dir-mount-point /prefetch/output --env-files /tmp/prefetch.env --env-files /tmp/prefetch-env.json \
    --input "$(cat "$scratch/input.json")"
"$engine" run --rm --entrypoint sh -v "$scratch/original:/var/workdir/source:ro,Z" \
    -v "$output:/var/workdir/cachi2/output:Z" -v "$scratch/prepare.sh:/prepare:ro,Z" \
    "$(cat "$scratch/image")" /prepare
