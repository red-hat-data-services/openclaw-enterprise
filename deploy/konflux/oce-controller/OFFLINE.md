# Controller hermetic build

The controller PipelineRuns request RPM, generic and pnpm inputs from Hermeto.
The first two provide signed Hummingbird RPMs and the SHA-512-pinned pnpm
tarball plus the pinned corepack tarball. The pnpm input supplies the lockfile package inventory for the SBOM.
The controller pipeline then extends that artifact with a native pnpm store
and the receipt from pnpm's seven-day minimum-release-age verification. The
connected pnpm step uses the original lockfile in an empty project with
lifecycle scripts disabled. The build receives the original source revision
and mounts the finished artifact at `/prefetch`.

The build installs the locked RPM transaction for its architecture with all
repositories disabled, verifies the tool digest, and runs a fresh frozen
production install with networking disabled. Optional dependencies and
lifecycle scripts are disabled. pnpm verifies the original lockfile against
its own cached policy result. The controller explicitly overrides Hermeto's
trust setting for rewritten lockfiles.

## Reproduce

Run `deploy/konflux/build-local.sh oce-controller` from the repository root
with Podman, Python 3 with PyYAML, and Git. Set `AIPCC_KONFLUX_DATA` to the
reviewed aipcc-konflux-data checkout to use a local Task definition. Otherwise
the helper reads the definition from that repository using the GitHub CLI.
The controller variant selects prefetch task 0.12.1 with multi-architecture
Hermeto 0.65.1 for RPM repository metadata generation.

To prefetch once and reuse the inputs on both build architectures, run
`deploy/konflux/oce-controller/prefetch-local.sh "$output"` with an empty
directory, then set `CONTROLLER_PREFETCH_DIR="$output"` when building. Select
a native Podman host for each architecture. The helper also accepts
`CONTAINER_ENGINE=docker` for the prefetch containers.

## Refresh

Regenerate the RPM lock against the pinned builder from this directory with
`rpm-lockfile-prototype --outfile rpms.lock.yaml rpms.in.yaml`. The requested
packages are git-core, gzip and tar. The solver accounts for the packages
already installed in each architecture's builder. The runtime stage installs
no additional RPMs.

When the root packageManager pin changes, update the generic artifact and
the trusted prefetch Task's tool pin together with the component build args.
When the workspace supply-chain policy changes, review the connected Task's
policy and re-run the offline build with a fresh prefetch artifact.

The PMT source is `agentic-base-images/main/config.yaml` in
`red-hat-data-services/aipcc-product-management-configs`. The pipeline and
Task are in `red-hat-data-services/aipcc-konflux-data`. Make those definitions
available before enabling the generated PipelineRuns on the component.
