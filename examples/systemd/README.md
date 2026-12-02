# Run the managed service

This is a manual user-service recipe for the combined Arke dashboard or standalone
conversation service. It does not change the original `install-service.py` default.
Prepare and review the configuration before installing the unit. One service process
owns each conversation database and bus database.

## Prepare before stopping an existing installation

1. Record the current source revision, service unit, configuration, keys, effective
   bus database/log paths, listener address, and client URL. Check environment overrides
   such as `ARKE_DIR`, `ARKE_LOG`, `ARKE_CONFIG`, and `ARKE_URL`; do not print credentials.
2. Install the selected dependencies with `make setup EXTRAS="web bus-tools"` for Codex
   or `make setup EXTRAS="web claude bus-tools"` for both adapters. Install dashboard assets
   with `make setup-assets`. These recipes do not install or authenticate native CLIs.
3. For container profiles build a revision-specific image, for example
   `docker build -f Dockerfile.agent -t arke-agent:REVISION .`, and put that exact tag
   in each profile. Retain the previous image for rollback. Rebuild supervisor and
   worker together; the wire protocol does not negotiate mixed code versions.
4. Copy `agents.example.toml` to `.local/agents.toml` and edit it. Use absolute paths
   for state, assets, workspaces, native homes and `bus_config`. Web paths otherwise
   resolve relative to the web config; legacy bus paths resolve against the checkout
   or installed package root. Never assume the two rules are interchangeable.
5. For the combined dashboard set `[web].dashboard=true`, reference the existing bus
   config, and explicitly set `[web].host`, `port`, and `allowed_hosts`. Legacy
   `server.port`, `tailscale`, and `browser_hosts` do not configure this listener.
   Preserve the existing reachable address/port where practical. For standalone use
   a separate port and state directory, with `dashboard=false`.
6. Combined-dashboard hook clients need a separate bus key. Generate a private key
   using the existing [shared-key recipe](../../DOCS.md#experimental-shared-key-access),
   configure `server.experimental_require_key=true`, `server.key_file`, and each
   client's explicit `client.url` and `client.key_file`. Keep the web owner key separate.
   Check cached `arke server` settings and `ARKE_URL` agree with the configured origin.
7. Review `arke-managed.service`. Adjust checkout/config paths. Its absolute venv
   executable avoids shell activation. Set local profiles' `executable` to an absolute
   native CLI path, or supply an explicit PATH that includes those CLIs and Docker.
   User services do not source interactive shell startup files. Verify Docker access
   as the service user and complete the dedicated native-home login recipe first.

## Cut over

Stop and disable the old service before starting the new one. Leaving both enabled
creates a restart race, even though database locks prevent concurrent owners. With
all writers stopped, make the backup described below. Installing the example means
copying the reviewed unit into `~/.config/systemd/user/arke-managed.service`, running
`systemctl --user daemon-reload`, and then `systemctl --user enable --now arke-managed`.
These are operator actions, not actions performed by the repository setup targets.

Check `journalctl --user -u arke-managed` for startup errors. Open the dashboard with
the owner key. Verify old messages and unread mail, then register/message a terminal
agent using its normal hooks. Verify managed conversations remain paused after a
restart and only run after explicit owner action. Existing hook paths need no change
when the checkout remains in place.

`KillMode=mixed` gives the supervisor SIGTERM first and provides a final service-wide
SIGKILL fallback for local processes. The 180-second stop budget accommodates HTTP
drain, worker cleanup, watcher joins and accepted bus operations. Docker containers
belong to the Docker daemon; the service cgroup does not replace worker/container
cleanup. Foreground local execution cannot guarantee termination of tools that
deliberately detach from its process group. Use containers for shared execution.

## Back up and restore

Stop every writer to the selected data, including terminal/native agents sharing
native homes or application workspaces. Copy the following as a consistent set:

- Bus state, SQLite WAL siblings, event log, configuration and keys.
- Conversation state and web access keys.
- Native homes, including authentication and native conversation history.
- Application workspaces/databases.
- Service unit, source revision, dependency lockfiles and worker image tags.

Protect backups as credentials. Do not copy only a live SQLite database. The existing
bus backup command backs up the bus; it does not include managed-agent state or native
history. Restore the set to the same absolute locations, because saved execution
bindings intentionally reject relocated workspaces/native homes. Do not delete state
to bypass a binding error.

Before an upgrade prepare the new dependencies and images, stop all writers, take
the backup, then update and start the matching supervisor/image versions. Verify
paused recovery and a small explicit operation before admitting normal work.

For rollback, stop the new service, preserve a fresh copy of its state, restore the
previous source/dependencies/image/configuration and consistent backup, then enable
only the previous service. A pre-upgrade backup loses work accepted after it was
taken. Do not call that a lossless downgrade or mix old and new database snapshots.
The disposable cutover test checks current bus compatibility and snapshot restoration;
it does not establish arbitrary older releases can read newer managed state.

See [managed-agent documentation](../../AGENTS-WEB.md) for container login and access
rules. Trusted-network deployment remains the supported scope; public hosting needs
an independently configured protected transport and appropriate operational controls.
