# Multiple people, shared agents

Named access gives each person one revocable token. Everyone with chat access sees
shared conversations; designated operators get additional controls through permission
groups. This works in the standalone app and combined dashboard. The dashboard also
provides project chats, starting with `/humans` with no agents subscribed by default.

## Setup

Use [multiplayer.agent.example.toml](multiplayer.agent.example.toml). Create the workspace
and dedicated native home, build the worker image, and authenticate the native subscription
as described in [AGENTS-WEB.md](AGENTS-WEB.md). Native subscription login and web tokens
are separate. This change introduces no API-key requirement or automatic paid fallback.

Create accounts locally, using the same `state_dir` as the web configuration:

```bash
uv run --locked --all-extras arke-access --state .local/multiplayer-state add-user alice --group admin
uv run --locked --all-extras arke-access --state .local/multiplayer-state add-user bob --group member
uv run --locked --all-extras arke-access --state .local/multiplayer-state add-user carol --group operator
uv run --locked --all-extras arke-web --config multiplayer.agent.example.toml
```

Each add-user command prints that person's token once. Deliver it privately and enter it
in the browser. Tokens stay in the tab's session storage; only their SHA-256 hashes are
stored in `access.sqlite3`. There is no web registration or public account-management API.
Use TLS at your reverse proxy when exposing the service across a network, and configure
explicit `allowed_hosts`. Do not put tokens in URLs.

For a reverse proxy on the same machine, add these settings to `[web]`:

```toml
allowed_hosts = ["arke.example.com"] # Your public hostname
trusted_proxies = ["127.0.0.1", "::1"] # Only the proxy's upstream source addresses
```

The proxy must preserve the public `Host` header (including any nondefault port) and
overwrite `X-Forwarded-Proto` with the external scheme, `https`. Keep Arke's listener
on loopback when the proxy is local. For a remote proxy, configure its specific source
IP or network and restrict access to the upstream listener. Forwarded headers are
ignored by default and from clients outside `trusted_proxies`; wildcard trust is not
supported. No custom server entrypoint is needed.

An operator can create the first conversation from a published profile. Native execution
starts with its first message. People send messages into one serial queue; each accepted
direct-chat message becomes one turn. Messages show the authenticated author's name.
Every tab uses one account at a time. Lock the tab before signing in as someone else.
Drafts and retry receipts belong to that account, not the next person who signs in.

## Permissions

Groups contain permission nodes. A person can belong to several groups. Grants combine;
an explicit deny wins over every grant. Missing permissions are denied. Exact nodes and
terminal namespace wildcards such as `arke.agent.*` are supported. There is no numeric
role hierarchy, inherited group graph, or per-project ACL yet.

| Default group | Permissions |
| --- | --- |
| `member` | `arke.chat.read`, `arke.chat.send`, `arke.project.read`, `arke.project.send` |
| `operator` | Member permissions plus `arke.agent.*` |
| `admin` | `arke.*` |

| Node | Direct UI/API operation |
| --- | --- |
| `arke.chat.read` | Read shared conversations, history, and live events |
| `arke.chat.send` | Queue a direct message |
| `arke.chat.private` | Access private conversations/profiles, in addition to the relevant operation permission |
| `arke.agent.create` | Create an agent from an eligible configured profile |
| `arke.agent.interrupt` | Interrupt and redirect; also required with `stop` for Stop now |
| `arke.agent.stop` | Stop after the current turn |
| `arke.agent.resume` | Resume paused work |
| `arke.agent.approve` | Answer native permission/tool approvals |
| `arke.agent.shell` | View a running container's shell command; executing it still requires Docker access on the Arke host |
| `arke.agent.archive` | List archived agents, archive, and restore |
| `arke.agent.queue` | Discard queued work or resolve uncertain delivery |
| `arke.project.read` | List declared rooms and read their exact-target message feeds |
| `arke.project.send` | Post to declared rooms |
| `arke.project.manage` | Declare a project via `POST /api/projects` with `{"path":"/room"}` |
| `arke.dashboard.read` | Full legacy bus views; also requires `arke.chat.private` because they include private agent metadata |
| `arke.host.read` | Legacy files, git, native transcripts, host analytics; also requires full dashboard access |

Full dashboard sends require `arke.project.send`; color changes require
`arke.project.manage`. Agent-only endpoints such as hooks, acknowledgements, and session
registration reject human tokens, including admins. Existing trusted machine bus keys and
managed-worker capabilities retain their separate scopes. Never give those credentials
to chat users. When migrating terminal/hook clients from the owner key, configure the
bus's `experimental_require_key` and `key_file`, and point each client's `client.url`
and `client.key_file` at that bus credential ([setup](DOCS.md#experimental-shared-key-access)).
Managed agents use their scoped capabilities without this setup. The old dashboard is a privileged host/bus view; ordinary members use
**Project chats** in `/chat`.

Change groups or revoke access without restarting:

```bash
uv run --locked --all-extras arke-access --state .local/multiplayer-state set-group reviewer --allow arke.chat.read --allow arke.agent.approve
uv run --locked --all-extras arke-access --state .local/multiplayer-state set-group no-stop --deny arke.agent.stop
uv run --locked --all-extras arke-access --state .local/multiplayer-state set-groups bob --group member --group reviewer
uv run --locked --all-extras arke-access --state .local/multiplayer-state disable-user bob
uv run --locked --all-extras arke-access --state .local/multiplayer-state rotate-token carol
```

`set-groups` replaces memberships; no groups means no permissions. `enable-user` restores
an account. Rotation invalidates its previous token and prints its replacement. Stable
user IDs keep old authorship and retry ownership intact. `users` and `groups` list current
configuration without exposing credentials. Local CLI administration is controlled by
filesystem access, not web permissions. Group changes and administrative actions are
recorded in the access database.

Every request checks current access, including bus writes waiting on a worker thread.
Open conversation streams recheck at least once per second. Project chat rechecks on
its two-second poll. Removing read access clears the browser view when detected; it
cannot retract information already downloaded. Revoking a sender does not cancel work
that was already accepted. An operator can stop execution or discard queued requests.
Control permissions do not grant read access: a control-only caller receives confirmation
without the conversation history. Switching credentials clears the dashboard composer;
an uncertain send remains tied to its original credential.

## Human permissions and agent tools

Human permissions govern direct browser/API controls. Agents retain their independently
configured delegation policy: disabled, wait for approval, or start immediately. A member
without `arke.agent.create` can ask an agent to create a child when that policy allows it.
The current human's permission set is never attached to the persistent native process.
Message author metadata identifies the speaker; it does not grant tool authority.

Shared parents can delegate only to shared profiles, and their children are shared.
Private parents can delegate only to private profiles. Both still require the existing
container, configured-target, child-count, and approval checks. No automatic continuation
is added. Lifecycle and queue changes commit together with their authenticated actor
records before affecting execution. Approval attempts and successful
native delivery are separate records, because a lost native acknowledgement is uncertain.

## Projects

Enabling `dashboard` in named mode declares `/humans` durably. It accepts posts with no
recipients and survives restart. New agents do not automatically join it, even when their
repository is named `humans`. Existing explicit memberships remain; agents may explicitly
join later. This is a shared room, not a confidentiality boundary. Project posts retain
normal bus delivery/coalescing semantics; the one-message/one-turn promise applies to
direct conversation messages.

Room history contains messages explicitly addressed to that project. It does not pull in
members' unrelated DMs or broadcasts. The old `human` destination is unchanged and remains
separate from `/humans`. Declaring an existing project makes its explicitly addressed
history visible to room readers; review existing `/humans` history and memberships
before enabling named mode on an existing bus. People are never registered as agent identities. Human authors
use stable IDs for deduplication and rate limits (60 posts per minute per destination
bucket); existing agent anti-loop limits are unchanged. Terminal and hook delivery also
identify named speakers while keeping `human` as the reply destination.

Room history starts with the latest page, then polls forward using a cursor without
skipping bursts of messages. Pages contain at most 100 messages and 1 MiB of message
data. Earlier history is pageable; browsing it continues checking access without
repeatedly downloading the latest messages. Refreshing the agent list preserves the
current room and draft.

## Migration and deployment

Back up the stopped service's conversation database, bus state, and configuration before
upgrading. Named mode is explicit: set `named_users=true` and `shared_profiles=[...]`;
remove `shared_profile`, `owner_key_file`, and `chat_key_file` from that configuration.
There is no owner-key bypass in named mode. Existing legacy-mode deployments are unchanged.

Existing conversations remain private. Use fresh shared profiles with fresh dedicated
native homes, separate from private histories and service state. Startup refuses a shared
profile with recorded private native activity. A private conversation is never published
just by changing configuration. Shared publication is saved on each new conversation;
changing its profile's sharing boundary prevents resuming it under the changed binding.
Old messages without an identified author remain labeled as legacy human messages.

The new schema adds columns to conversation/request tables and an access database, and
stores declared projects in the existing bus state. Downgrading is not a supported way
to preserve these access boundaries; restore a backup if rolling back the deployment.
Review configured worker mounts and proxy/TLS, create accounts, then rehearse with two
browsers on the target server before inviting users. CI tests use fake/offline adapters,
never vendor credentials or paid model calls.
