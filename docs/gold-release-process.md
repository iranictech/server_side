# Gold release process / CI and controlled delivery

## Branches

The Gold integration commit has both the independently tested Gold baseline
and feature/journal-role-permissions as parents. Five conflicts deliberately
retain the tested Gold changes (assignment normalization, active-role security,
and SQLite/PostgreSQL regression tests). The feature-only upstream CI trigger
and COI integration document are preserved. The default main branch has its
own divergent upstream history; do not force-reset it or merge blindly.

## Delivery

The Gold quality workflow tests the exact SHA independently on SQLite and
PostgreSQL, checks real PostgreSQL migrations, and requires all four groups
to pass. Only a successful gate on an allowed non-PR branch can publish
`gold-release-<commit>`, containing a tracked-source git archive, SHA256SUMS,
and release.json (the repository, SHA, run ID, attempt and branch).
The archive does not include untracked server files, settings.py, the virtual
environment, database, or files installed outside Git (including the optional
submission_proof plugin). Texture is an unpopulated legacy gitlink.
A green release is a deliverable candidate, not automatically a live deployment.

## Opt-in staging delivery

The default is disabled. An administrator may configure the GitHub repository
variable GOLD_STAGING_ENABLED=true and environment gold-staging (restrict
deployment branch to feature/journal-role-permissions; set required reviewer
if supported). Set these environment secrets:
GOLD_STAGING_HOST, GOLD_STAGING_USER, GOLD_STAGING_SSH_KEY,
GOLD_STAGING_KNOWN_HOSTS (independently verified server host key line).
Use an SSH key dedicated to a **non-root staging-only** Unix account. No sudo,
production file access, shared live database, or production service rights.

Install `ops/gold_staging_receiver.py` in an administrator-controlled path such
as /usr/local/libexec/gold_staging_receiver.py (root:root 0755), outside the
incoming source. Python 3.12+ is required. Create a private state directory
owned by the staging account. In that account's authorized_keys use a single
restricted entry, with the actual path and public key:

```
restrict,command="/usr/bin/python3 /usr/local/libexec/gold_staging_receiver.py --state /home/gold-stage/gold-cd" ssh-ed25519 <DEPLOY_PUBLIC_KEY>
```

Only the exact gold-receive SHA SHA256 command is accepted. The receiver
checks archive size, SHA256, path safety, required project files, immutable
release identity and atomically updates the candidate pointer under the
staging-only state folder. The included contract tests cover successful and
repeated delivery, checksum failure, command injection, archived-path
traversal/symlinks/runtime settings and immutable-revision conflicts.
The receipt prints the exact commit and digest. Staging delivery is not service
activation: the candidate pointer is intentionally never used by live Janeway.

## Activation and production safety

Actual application activation requires a separate validated target: a dedicated
staging service with isolated configuration, DB, media, emails, system
dependencies, external plugins, static build and health checks. Before
activating any release on production, reconcile the dirty production tree and
historical migration records against the candidate; back up database and
code, verify migrations in a private production-like clone, record rollback
and validate authenticated workflows. Never copy the archive over the live
directory or run `git reset --hard` or unrestricted `migrate` on this server.
No automatic production deployment has been enabled. Provision and review
activation separately with the system administrator before setting up production
credentials or a privileged deployment service.
