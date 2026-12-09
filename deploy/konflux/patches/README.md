# Konflux build patches

Fork-only patches to upstream-owned files, such as `pnpm-lock.yaml` and
`pnpm-workspace.yaml`. The Konflux controller build applies every `*.patch`
in this folder to its build context with `git apply`, before it installs
dependencies. The upstream files in the repository stay unchanged, so upstream
syncs never conflict with these fixes.

Restrict these patches to what the install reads: version pins and lockfile
changes. The recipe's final stage copies the manifests from the unpatched
build context again, so a patch that rewrites runtime behavior (an `exports`
or `main` field, for example) would affect the install but silently revert in
the shipped image. For such changes, patch the source file itself or carry
the fix upstream.

No patches are currently carried. List new patches in a table with their image
and drop condition, as earlier patches did.

The runtime image does not apply these patches. It installs the OCE workspace
dependencies only to compile the repository-credentials client, and it ships
the compiled client without them.

## When a patch no longer applies

The build fails with the name of the patch. Check upstream main:

- Upstream ships the fix: delete the patch and its table row.
- Upstream changed nearby lines: regenerate the patch. Make the change on a
  clean checkout of main, then save the diff with its header:

  ```sh
  git diff -- pnpm-lock.yaml pnpm-workspace.yaml   # append below the header
  git checkout -- pnpm-lock.yaml pnpm-workspace.yaml
  git apply --check deploy/konflux/patches/<name>.patch
  ```

Patches apply inside the assembled build, so adding or regenerating one
needs nothing beyond a green `python3 deploy/konflux/assemble.py --check`.
