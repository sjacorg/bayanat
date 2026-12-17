# Bayanat Auto-Update Runbook

Short operator reference for the `bayanat update` flow.

::: warning Requires v5.0.0 or later
Releases before v5.0.0 do not ship an `update` command. Getting an older install
onto v5 is a one-time manual step, documented in
[Upgrading](/deployment/upgrading#upgrading-to-v5).
:::

## Triggering an update

Updates are applied from the shell, as root:

```
sudo bayanat update [<tag>]     # defaults to the latest release
```

Root is required to stop and start services, write to `/opt/bayanat`, and take
snapshots. To see what an update would move you to without changing anything:

```
bayanat update --check
```

The installed CLI fetches and verifies the release, then hands the rest of the
update to the CLI shipped inside that release, so the code that stops services,
migrates and switches is always the target version's own.

The update runs in the foreground and prints each phase as it goes. It is not
backgrounded, so run it inside `tmux` or `screen` on a connection you do not
trust to stay up. Service logs during the window:

```
sudo journalctl -u bayanat -u bayanat-celery -f
```

## What the admin interface shows

The interface is read-only for updates. It never applies one, and this is a
deliberate security boundary rather than a missing feature: a web-reachable
update turns an authenticated admin session into root-level code execution on
the host, because the trigger would need a passwordless sudo grant to something
that installs and runs new code. Applying updates from the shell removes that
path entirely. The same reasoning keeps restores on the CLI.

- A background check runs every 6 hours and caches the latest published
  release.
- Administrators get a notification when a newer release appears, and a chip in
  the navigation bar linking to its release notes.
- The snapshots page lists pre-update snapshots. Restoring stays on the CLI,
  deliberately: a restore drops and recreates tables and should not be one
  click away in a browser.

## Expected timing

| Phase | Duration | Production impact |
|---|---|---|
| PREPARE (fetch + deps) | 1-5 min | None, old version serves traffic |
| Stop services | ~3 s | 502 from Caddy begins |
| Snapshot (`pg_dump -Fc`) | 10-60 s | 502 |
| Migrate (`flask db upgrade`) | 1-30 s | 502 |
| Swap + start services | ~5 s | 502 |
| Verify (health probe) | 1-10 s | New version serving |
| **Total visible downtime** | **~30-90 s** | |

Caddy returns `502 Bad Gateway` during the maintenance window. Browsers
retry automatically; partners see a brief "service unavailable" view.

## Release verification

The updater downloads each release as a signed tarball and verifies it against
a pinned minisign key before installing. An unsigned or
tampered release is refused during PREPARE with `Release <tag> is unsigned` or
`Signature verification FAILED`, and nothing is installed. If you hit this on a
legitimate release, the release is missing its `.minisig` asset; see
[release-signing.md](release-signing.md).

## If something goes wrong

### Migration failed (Alembic transaction rolled back)

Nothing to do. Services restart on the previous release automatically.
The UI shows the `error` field. Report the broken release; the previous
version keeps running.

### Health check failed after swap (rollback succeeded)

Nothing to do. The updater reverted the symlink and restarted on the
previous release. The pre-update snapshot is retained at
`/opt/bayanat/shared/backups/`.

One exception: if the previous release predates v5.0.0, the updater reverts the
symlink but leaves the services stopped and reports NEEDS_INTERVENTION. That is
deliberate. The database has already been migrated, and an older release running
against a newer schema is worse than being down. Restore the snapshot it names
to finish the recovery.

### NEEDS_INTERVENTION

Reached when the new release was broken and reverting the code did not, on its
own, produce a healthy install: either the previous release also failed its
health check, or it predates v5.0.0 and cannot serve the migrated schema.
Services are left stopped, so the web server returns 502 rather than exposing a
half-working application. Recover:

```
sudo -u bayanat bayanat status            # read-only; confirm state
sudo bayanat snapshots                    # list snapshots (needs root)
sudo bayanat restore pre-<ts>.dump        # restores DB (needs root)
sudo systemctl start bayanat bayanat-celery
```

Then file a bug with the update output and `journalctl -u bayanat -u bayanat-celery`.

### Stuck state (process died, state file orphaned)

```
sudo bayanat update --recover
```

### When `bayanat update` cannot complete

`bayanat update` is the recommended way to upgrade an installer-managed install. When it stops:

- Fix the cause it reports, then run `sudo bayanat update <tag>` again.
- If an update was interrupted, follow the recovery steps above, then retry.
- If the `bayanat` command itself is broken, reinstall only the script from the verified release tarball, as in [step A1](/deployment/upgrading#a1-install-the-v5-cli) with `TAG` set to the target release, then retry the update.
- Never install a release that fails signature verification, and do not run `bayanat install` over an existing installation.

## Snapshots

- Location: `/opt/bayanat/shared/backups/pre-*.dump`
- Format: `pg_dump -Fc` (PostgreSQL custom format)
- Retention: last 5 snapshots OR last 30 days, whichever is greater
- Override retention: `export BAYANAT_SNAPSHOT_RETENTION_DAYS=60`
- List: `sudo bayanat snapshots` or visit `/admin/snapshots/` in the UI
  (read-only)
- Restore: `sudo bayanat restore <name>` (prompts for confirmation;
  stops services; restores the database; switches the code back to the
  release the snapshot was taken on; restarts services). Refuses, changing
  nothing, when that release is no longer on the server. Requires root. Not
  available from the web UI by design.

## Files

| Path | Purpose |
|---|---|
| `/usr/local/bin/bayanat` | The CLI script |
| `/opt/bayanat/state/update.json` | Current update state (sanitized JSON) |
| `/opt/bayanat/state/update.lock` | PID lock file |
| `/opt/bayanat/shared/backups/` | Pre-update snapshots |
| `/health` (Flask endpoint) | 200 = DB + Redis reachable |

## Manual CLI reference

Commands marked `(root)` require `sudo bayanat ...`; the others can run
as the app user via `sudo -u bayanat bayanat ...`.

```
bayanat update [<tag>]       (root)  default: latest GitHub release
bayanat update --check               show current vs latest; no changes
bayanat update --recover     (root)  recover a stuck state file
bayanat harden [--force]     (root)  migrate onto the hardened layout; --force re-applies it (updated units)
bayanat snapshots            (root)  list pre-update snapshots
bayanat restore <name>       (root)  interactive restore from a snapshot
bayanat status                       version + services + unit drift + update state
```
