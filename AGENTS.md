# Removing / Archiving Old Applications

When asked to remove or archive an old application, move the application's manifests to `archive/` directory using `git mv`. If the app used Authentik (OIDC, proxy, or groups), also delete its Authentik application, provider, and app-only groups (see `scripts/authentik`).

# Flux and State

This is a Flux backed repository, as such, pushing to the repository will trigger a Flux reconciliation, affecting the cluster. You should never do this without permission.

# Layout and Verification

Workloads live under `kubernetes/<domain>/<app>/` (no `apps/` prefix). Run `scripts/check` (or `scripts/check ks <name>` / `scripts/check --base HEAD`) before committing manifest or script changes to run ShellCheck and `flate test` matching `.github/workflows/ci.yaml`.

# Comments in Manifests

Comment only what a reader can't get from the YAML and its schema: why a
value was chosen, a measured limit, an upstream bug or version requirement,
or a gotcha. Keep each to a line or two and link the issue or PR when there
is one. What a field does and what it's set to are already in the YAML, so
leave those uncommented.

# Miroir Storage and Backups

Read `kubernetes/storage/miroir/README.md` before any kopiur restore, Miroir/StorageClass/`MiroirVolume` change, planned node downtime (`autoEvict`), or quorum/split-brain alert. Backups use kopiur only (VolSync and Rook/Ceph are archived).

## Agent skills

### Issue tracker

Issues and specs are tracked in this repository's GitHub Issues via the `gh` CLI.

### Triage labels

Triage with the labels that already exist on the repository (`gh label list`).
`ready-for-agent` marks an issue that is fully specified for an unattended agent.

### Domain docs

This repository uses a single-context domain-doc layout: the shared domain
language lives in `CONTEXT.md` at the repository root.
