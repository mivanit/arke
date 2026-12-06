# Managed agents and the reusable conversation interface

Arke's message bus and web console remain the main interface for discovery,
messaging, transcripts, and activity. Managed agents join that interface alongside
agents started in terminals. The conversation service and chat component also run
independently as a standalone, persistent, browser-interactable agent.

Arke has five independently usable pieces in this repository:

| Piece | Code | Requires |
|---|---|---|
| Native harness adapters | `arke/harnesses/` | Codex CLI, or Claude CLI and the `claude` extra |
| Agent bus | `arke/server.py`, `client.py`, `storage.py` | Python; existing terminal integration remains supported |
| Single-agent web interface | `arke/sessions.py`, `webapp.py`, `web/chat.js` | The `web` extra and a harness |
| Full dashboard | `arke/dashboard.py`, `web/console.html` | The web interface, bus, and `bus-tools` extra |
| Container deployment | `arke/runner.py`, `Dockerfile.agent`, `compose.agent.yml` | Docker; Compose for the whole-service example |

Importing `arke`, its adapters, or the conversation manager does not load bus configuration.
The bus remains usable through its existing commands. OpenCode and Antigravity are not implemented.

## Run the standalone app

The [standalone agent example](examples/standalone/README.md) runs a standalone,
persistent, browser-interactable agent on its own port. It includes installation
recipes and SQLite inventory tools as one example application. It uses no bus or dashboard.

```bash
uv sync --locked --all-extras
uv run --locked --all-extras arke-web --config agents.example.toml
```

Open `http://127.0.0.1:7780`. On first startup, the app generates a private access key at
`.local/conversations/owner.key`. Read that file locally and enter it in the browser. Keys
are kept in the current tab's session storage, never in URLs. Locking the tab removes its key.

In a shared conversation, **Unlock owner controls** accepts the owner key without
leaving the conversation. An incorrect key leaves chat access and the draft intact.
Owner access applies to the entire service, including private conversations and the
dashboard. Credentials remain available across reloads and navigation between the
dashboard and conversations in the same tab.

**Lock owner controls** returns to chat access when that tab has a chat key.
Private conversations disappear from the view; their drafts are never copied into
the shared conversation. **Lock this tab** removes all access keys from the tab.
Locking does not revoke a key held elsewhere or undo operations already accepted
by the server. A native Codex or Claude subscription login is separate from these
web access keys.

Sign in using the native `claude auth login` or `codex login` flow before submitting a
message. The app does not collect vendor credentials. It launches background CLI processes
over pipes: there is no hidden terminal, tmux session, or terminal emulator. Creating an
agent creates its saved conversation; the native process starts when its first message runs.
The web app owns a subprocess worker for each running conversation. In the default `local`
mode that worker runs with the owner's machine access; a subprocess is not a security
boundary. Owner-only operation does not require Docker.

Profiles select the harness, existing working directory, instructions, model if desired, and
application-provided MCP tools. Only startup configuration supplies executable paths, launch
arguments, native resume references, and tool definitions. The browser selects a named profile.
Agents have fresh conversations but share files when their profiles use the same directory.
Arke never creates Git worktrees. A saved conversation cannot be resumed under a different
harness, working directory, runner, or recorded native storage location; create a fresh
conversation instead. Container profiles also select a trusted worker image and an existing
dedicated `native_home`. The `native_home` setting is rejected for local profiles: local CLIs
use their normal native configuration and environment-selected locations. Mount only
directories whose entire contents the agent is permitted to access, including any sockets
inside them.

The adapters require subscription authentication. Billing override environment variables are
rejected, and effective native authentication is checked before a prompt is submitted. Claude
uses the installed CLI with the official Python SDK; Codex uses app-server's stdio protocol.
There is no automatic API fallback. Expired login, incompatible native versions, and rate-limit
failures leave an actionable error and a paused queue. Administrator-enforced provider settings
can still prevent subscription use; the app does not override organizational restrictions.

Technical subscription support is separate from whether a personal plan permits a shared
service for several people. Review the provider's terms for that deployment. Arke does not
provide a token broker or account-sharing mechanism.

## Multiple human users

For individual tokens, permission groups, shared conversations, and project chat, see
[MULTIPLAYER.md](MULTIPLAYER.md). Named mode works with this same standalone component
and the full dashboard. The owner/chat-key setup below remains supported as legacy mode.

## Share a standalone, persistent, browser-interactable agent

Use `shared.agent.example.toml` for a separate shared service. It has its own port setting,
state, selected workspace, and native home. Set `shared_profile` to its container profile and
configure a distinct `chat_key_file`. Everyone using that chat key sees one conversation.
Chat access permits sending and redirecting messages. Anyone who authenticates
with the owner key can create private agents, release held messages or recovery
pauses, resolve uncertain outcomes, and approve tools. These are credential-based
permissions; a chat user can unlock owner controls in the same conversation.

Startup validates the proposed sharing configuration before creating a fresh conversation
and storing its shared identity. Restart reopens that exact conversation. An existing private
conversation is never selected just because its profile matches. If that profile already has
private activity, startup refuses sharing; configure a fresh shared profile and dedicated native
home. The shared profile and native home are reserved for the shared conversation; use a
separate profile/home for private conversations. A rejected configuration can be corrected
using the same database, preserving private conversations.

An older version could leave an unused shared binding after rejecting setup. With the service
stopped, its owner can remove only that empty binding:

```bash
uv run --locked --all-extras python -m arke.repair_sharing .local/shared-state/conversations.sqlite3
```

The command takes the normal database lock and refuses a binding with any requests, history,
or native session reference. It preserves private conversations and cannot reset an established
shared conversation. Do not remove the state directory to repair sharing.

Shared general-purpose agents require `runner = "container"`. The web/session service stays
on the host and launches an isolated worker. Only the selected workspace and dedicated native
home are mounted into it. Both mounts are checked against Arke's private state, configured
control files, other profiles' native storage, and recorded private storage for removed or
renamed profiles. The checks also protect the current owner's native data locations, including
`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, and their defaults. They run at startup and again before
launch; changing a saved path or retargeting a symlink does not silently change the binding.
The worker receives scoped commands and events, not the owner key or Docker socket. The same
container must not hold both the shared worker and Arke's administration state. See the setup
below.

Container workers use Codex's supported `externalSandbox` turn policy: Docker provides
isolation, so Codex does not attempt to create another Linux sandbox inside it. The policy
is applied on every turn, including after resume. Command approval remains `untrusted` with
the owner as reviewer. Local workers retain Codex's `workspace-write` sandbox. The runner
selects this automatically; it is not a profile setting or an environment-variable override.
Docker's read-only image, mount restrictions, dropped capabilities and resource limits are
unchanged. Production containers retain their configured network access; CI disables it.
Rebuild `Dockerfile.agent` when updating Arke so the supervisor and worker run the same code.

New conversations record their effective native storage roots. Legacy rows retain unknown
historical roots rather than guessing from the current environment. Current defaults and
known private locations are protected, but Arke cannot discover an older custom location that
was never recorded. Include such private paths in `WebConfig.protected_paths` when embedding,
and keep them outside selected shared mounts.

This boundary protects Arke administration and other conversations. The native CLI needs its
subscription login, so tools inside its worker may read credentials in that worker's native
home. A dedicated home limits what is exposed; it does not hide those credentials from the
worker. Do not mount the owner's whole home or reuse private native session history.

Supply application operations as MCP tools in the profile; the standalone service
needs no bus. Your application should own database validation and transactions. Configure
paths and endpoints that are available inside the worker. Agent interruption is not a rollback
of writes already performed.

The default listener is loopback. To expose it on the LAN, change `host` and list the machine's
actual hostname/IP in `allowed_hosts`. Host and same-origin checks apply even with a valid key.
The server does not trust forwarded headers by default. For TLS termination with `arke-web`,
set `[web].trusted_proxies` to the proxy's source IP addresses or CIDR networks (for example,
`["127.0.0.1", "::1"]` for a local proxy). The proxy must preserve the public `Host` header
and overwrite `X-Forwarded-Proto` with the external scheme. Keep the listener on loopback
for a local proxy. See [the multiplayer setup](MULTIPLAYER.md) for an example. Wildcard and
all-address networks are rejected. An embedding server that serves `create_app()` directly
must apply its own equivalent trusted-proxy policy; `server_config()` supplies this policy
for Uvicorn.

## Let managed agents create child agents

Delegation is configured for each source profile and is disabled by default:

```toml
[profiles.main.delegation]
mode = "approval"  # disabled, approval, or automatic
profiles = ["research", "implementation"]
max_children = 4
```

The native worker needs the MCP SDK to expose these tools. `Dockerfile.agent`
already installs it. For a local Codex parent, include the existing `bus-tools`
extra when installing dependencies, for example `make setup EXTRAS="web bus-tools"`.
That extra installs tool dependencies; it does not start or require an agent bus.

The listed targets must be existing container profiles with prepared workspaces
and native homes. The reserved shared profile cannot be a target. Listing a
profile grants the source agent access to that profile's configured environment,
including existing workspace files and native history. Use dedicated target
profiles when that data should be separate. Arke does not create worktrees, copy
subscription credentials, or let agents choose executable paths or mounts.

| Mode | New child request |
|---|---|
| `disabled` | Rejected |
| `approval` | Saved as a paused conversation with its initial task queued |
| `automatic` | Saved, then scheduled to execute its initial task |

In approval mode, an owner opens the child, reviews its current queue, and clicks
**Resume queue**. This starts normal queue processing; it is not approval of one
immutable task. To reject the requested work, discard its pending tasks and then
archive the child. Archive does not silently discard work.

The child limit counts all unarchived direct children, including paused, running,
and completed children. Only owner archive actions release capacity. A child
created by an agent cannot create further children, even if its profile allows
delegation for owner-created agents.

Creation records the child, initial task, and request receipt together. An exact
retry returns the same child without resuming, restoring, or duplicating it;
reusing the request ID with different content is rejected. If execution cannot
start after acceptance, the child remains saved and paused with an error.

Eligible managed agents receive `request_agent` and `inspect_child` tools.
`request_agent` accepts a configured profile, task, name, and stable request ID.
`inspect_child` reports only that parent's own child's state and a bounded latest
completed reply. Inspection does not wait for completion or schedule another turn.

Children are ordinary persistent conversations. They have their own history,
queue, and lifecycle controls, and owners can find them in the conversation list.
Use **Refresh agents** to find children created while the page was already open.
The chat key still opens only the designated shared conversation. Stopping or
archiving a parent does not stop or archive its children. Restart leaves all
conversations paused, regardless of their original delegation mode. Changing a
source profile's mode affects new requests only; it never starts old paused
children or removes the owner's ability to manage them.

The supervisor identifies the requesting parent through its current worker
connection. It rejects new creation after the parent starts stopping. Agents do
not receive the owner key. The native harness can invoke the service's own
delegation tools without a separate permission prompt; Arke still enforces the
configured mode before creating or starting a child. Other tools retain their
usual approval behavior.

Delegation is available to Arke-managed agents, including when the conversation
service runs without a bus. Terminal agents continue to use the existing hooks
and messaging interface; their bus credentials do not grant child creation.
In the combined dashboard, children join the bus and can exchange normal
messages with terminal and managed agents. Child completion does not generate
an automatic parent wake-up. An explicit message sent through the bus retains
normal delivery and wake behavior, and a paused recipient stays paused.

## Stopping and archiving agents

The owner can use **Stop after this turn** to pause the queue immediately, finish
any submitted turn, and release its worker. Pending approvals remain answerable.
**Stop now** interrupts the selected turn and releases the worker after cleanup.
Stopping during launch preparation leaves the unsent request queued. If a request
might have reached the harness but its outcome cannot be confirmed, it stays
uncertain until the owner inspects and resolves it.

**Resume queue** releases queued and held messages after cleanup. Sending a new
message while paused only queues it; neither a browser reconnect nor a service
restart resumes execution. Interrupt-and-redirect cannot bypass a pause.

**Archive** requires a stopped conversation with no pending or uncertain requests.
It hides the agent from normal lists and bus discovery while keeping its identity,
history, projects, and unread mail. New messages to its name or an old alias are
rejected; broadcasts and project posts skip it. Retrying an already accepted
message still returns its original receipt. **Show archived** reveals archived
conversations; their direct links also remain usable. **Restore** leaves the
conversation paused. Removed launch profiles do not prevent archive or restore,
but must be restored before execution resumes. The shared conversation
cannot be archived.

Paused agents keep unread mail in the bus inbox without creating new chat requests.
Resume permits one fresh notification attempt for unread mail, including when an
older notification was discarded. Existing pending notifications are reused.
Archive is complete on the bus only after synchronization succeeds; if publication
fails, the UI shows pending synchronization and the service retries. Startup
reconciles saved archive state before accepting traffic.

The reusable chat component owns stop/resume controls. The containing application
owns archive/restore and the conversation list. Owner-only POST endpoints under
`/api/conversations/{id}` are `/stop`, `/resume`, `/archive`, and `/restore`.
Every control requires `expected_control` from the snapshot's `control_token`;
Stop also requires `mode` (`after_turn` or `now`) and `expected_active` (the request
ID or null). A stale control returns 409: refresh and require a new click, never
retry it automatically against a newer turn. Archive/restore retain history;
there is no deletion operation.

## Queue and recovery behavior

* Committing a message to SQLite is the acceptance boundary. Known rejection checks happen
  first. If execution cannot be scheduled after acceptance, the request stays queued and
  paused with an error; retrying its ID returns that saved request. A definite rejection does
  not leave newly queued work behind. The SDK does not receive future queued turns in advance.
* Cleanup is visible as a stopping phase. Resume remains unavailable until the old worker has
  actually exited successfully. Ordinary messages submitted during cleanup can be accepted
  into the paused queue; they do not release the recovery pause. Failed cleanup retains
  ownership and requires inspection before restart.
* Interrupt-and-redirect targets the active request visible to that browser. The redirect runs
  only after the previous native response ends. Older queued messages become **held** until the
  owner resumes or discards them. Messages submitted afterward can run behind the redirect;
  they are not held simply because an older message is held. A full ordinary queue does not
  prevent a redirect.
* An interrupt acknowledgement alone does not prove that the turn ended. If completion cannot
  be confirmed within the deadline, Arke stops the worker and pauses for recovery; it does not
  guess the outcome and run the redirect.
* Tool approval and question responses use a separate control path. Stale and duplicate approvals
  cannot authorize another turn. Unsupported native request types fail closed.
* Before starting or resuming a Codex conversation, Arke waits for its configured MCP servers
  to finish connecting and listing tools. Failed discovery or a 30-second readiness timeout
  stops startup before a user turn is sent; explicitly disabled servers are skipped.
* Reloading a browser only observes the existing session. A slow or disconnected browser does
  not own the agent's lifetime.
* After a backend restart, all recovered conversations and pending messages are paused. New
  messages, including bus notifications, do not release them.
* A disconnect after submission can leave the request's outcome uncertain. Arke never blindly
  replays it. Inspect native history on the host, resolve the outcome in the UI, then explicitly
  resume. Resolution marks the old request handled; it does not rerun it.
* Message request IDs are durable and reject reuse with different content. The browser retains
  an uncertain HTTP submission for an explicit retry with the same ID and original message.
  **Stop retrying** forgets that browser retry while preserving the current draft. It does not
  cancel work or send a replacement. Check the conversation before sending again: the original
  request may already have been accepted or may still arrive.

One process owns each conversation database, enforced by a filesystem lock. Use one ASGI
worker. Native sessions, authentication, and the SQLite state must all persist if resume is
required. Arke records the conversation activity it observes; it does not import arbitrary
pre-existing native sessions into the browser. History is paginated, and event streams start
with a snapshot so reconnects do not depend on retaining every token event.

Live history pages contain at most 100 records and 256 KiB of serialized records.
Records larger than 8 KiB are represented by a **Load full output** button; the
original output stays in storage and is fetched through the same conversation
authorization checks. Preview-only updates omit history, and subsequent history
updates append new records. A client that falls behind receives a replacement
window with backward pagination available.

The chat component keeps at most 300 records and 1 MiB of serialized records in
each of its reading and live windows. **Earlier messages** freezes the reading
window while live updates continue separately; **Latest messages** returns to
the current tail. Expanded tool details survive live updates. Full output opens
one record at a time and is released when closed.

Output buffers have byte and record limits. Adjacent preview-text updates can be combined;
final messages, approvals, tool activity, session references, and completion keep their order.
A genuinely excessive backlog fails explicitly and pauses for recovery. Approval and interrupt
replies do not wait for the event consumer to make room. A reader failure is reported without
silently dropping an already accepted history record.

## Full dashboard and agent bus

Set `[web] dashboard = true` and optionally `bus_config` to an existing bus configuration file.
Stop the old bus process before starting the combined app; both honor the same bus state lock.
The dashboard uses the existing bus database and request dispatch code, retaining receipt and
terminal wake-up behavior. An explicit `bus_config` owns that instance's database, logs,
watcher settings, and transcript roots; another imported bus configuration cannot replace it.
Its **agents** link opens the reusable conversation interface, and managed agents in the roster
link directly to their conversations.

The combined dashboard requires the owner key for private bus routes, or the bus's configured
experimental shared key. Existing hook clients therefore need a matching `client.key_file` and
the combined server's port. The original standalone bus keeps its existing authentication behavior.

Managed agents receive four stdio MCP tools: `arke_list`, `arke_send`, `arke_inbox`, and `arke_ack`.
The worker forwards those calls over its existing connection to a capability scoped to its
own mailbox/tools. It does not need a localhost callback URL or the dashboard owner key.
Registration completes before its first tool call. Incoming mail queues a fixed instruction
to check the inbox; a full queue keeps mail pending without blocking other agents or startup.
The actual message content enters through tool output, preserving its origin as external data.

Managed inbox reads return bounded batches of complete messages, with delivery IDs covering
exactly those messages. The limits include encoded transport and tool-result overhead. After
consuming a batch, the agent acknowledges those IDs and, when `more` is true, reads the next
batch within the same turn. Individually oversized records are reported separately, remain
unread, and are omitted from delivery IDs. The agent should report them to the owner rather
than repeatedly poll. Existing standalone CLI inbox behavior is unchanged.

Remaining pages do not cause the backend to start another model turn. If a turn ends before
all mail is consumed, unread mail stays pending until an explicit request or genuinely new
mail arrives. A failed turn does not trigger an automatic continuation or repeated mailbox
wake-up.

Blocking bus operations run outside the web event loop and remain tracked even if their
requester disconnects. Long polls have separate capacity from short tool operations. Shutdown
stops new submissions and mailbox scheduling, wakes waiting requests, stops workers, and waits
for accepted operations and watcher threads before closing the bus database. Cancellation does
not undo an already committed message; retry it with the same request ID. If work cannot stop
within its deadline, shutdown reports failure and retains database ownership.

Manually started terminal agents still use the existing hooks and tmux support. Managed
agents do not need dummy tmux windows. This release does not rearrange existing tmux sessions.

## Embed the modules

`create_app(config)` is a standalone ASGI app. When mounting it inside another app, the host
must explicitly enter its service lifetime; mounting alone does not start or stop it:

```python
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from arke.webapp import create_app, service_lifespan
from arke.webconfig import load

child = create_app(load(Path("shared.agent.example.toml")))


@asynccontextmanager
async def lifespan(app):
    async with service_lifespan(child):
        yield


app = FastAPI(lifespan=lifespan)
app.mount("/agent", child)
```

There must be exactly one lifetime owner and one ASGI worker per conversation database.
Configuration and approval rights stay with the host application. When constructing
`WebConfig` directly, include private control-file paths in `protected_paths` so container
mount validation can reject overlaps with them.

The standalone command limits HTTP request draining to five seconds before service cleanup.
This prevents a browser event stream from holding shutdown open indefinitely. An embedding
server must also set a finite drain deadline: the child application cannot deliver its own
shutdown while the parent server is still waiting for an open response. For Uvicorn:

```python
import uvicorn

uvicorn.run(app, workers=1, timeout_graceful_shutdown=5, proxy_headers=False)
```

The HTTP drain deadline is separate from worker and database cleanup deadlines. Allow the
hosting process enough total shutdown time to complete those stages.

The browser component is a standard custom element. For the mounted example:

```javascript
import { ArkeChat } from '/agent/chat/chat.js';
const view = document.createElement('arke-chat');
document.body.append(view);
view.open({
  id: conversationId,
  request: (path, options) => authenticatedFetchReturningJSON('/agent' + path, options),
  owner: false,
});
```

The host's request function supplies authentication and returns parsed JSON normally, or a
streaming `Response` when `options.stream` is true. The supplied standalone HTML shell assumes
an origin-root deployment; the API and component support the prefix supplied by the host.
For a non-web application, use `Conversations` directly and call `close()` on shutdown.
Its default execution factory is the same owned `Runner` used by the web app, so
container profiles also work outside HTTP. The low-level `harnesses.adapter()`
factory accepts local execution only; it cannot silently bypass a container profile.

## Containers

For a shared assistant, build the worker image and create its two selected directories:

```bash
docker build -f Dockerfile.agent -t arke-agent:local .
mkdir -p .local/home-workspace .local/home-native
```

Sign in through the native CLI using that dedicated home. For the example's Claude profile:

```bash
docker run --rm -it --user "$(id -u):$(id -g)" \
  --env HOME=/home/agent \
  --env CODEX_HOME=/home/agent/.codex \
  --env CLAUDE_CONFIG_DIR=/home/agent/.claude \
  --mount "type=bind,src=$PWD/.local/home-native,dst=/home/agent" \
  --entrypoint claude arke-agent:local auth login
uv run --locked --all-extras arke-web --config shared.agent.example.toml
```

For Codex, change the example profile's harness to `codex`; use the same login command with
`--entrypoint codex` and arguments `login --device-auth`. No credentials are built into the
image. Read `.local/shared-state/owner.key` locally for administration, and distribute only
the separate chat key to chat users.

The host service needs access to a local Docker daemon. It starts workers with a read-only
image, separate process namespace, dropped capabilities, no privilege escalation, resource
limits, and only the selected workspace/native-home mounts. Worker images must be built
locally or otherwise installed first: launch does not pull an image automatically. The worker
has no Docker socket. The selected directories must be writable by the host service's UID/GID.

### Work on an existing repository

Set a container profile's `cwd` to the absolute checkout path, for example
`/home/miv/projects/foobar`. It appears as `/workspace` inside the worker. This is
the real checkout, including `.git`: edits, staging, commits, and Git configuration
changes persist on the host. Separate agents using that checkout share files and
can run concurrently. Coordinate edits and Git operations; the UI lists other
visible, unarchived agents using the same workspace. Refresh the agent list to
update it. No worktrees or copies are created.

Configure a commit identity in the dedicated native home, replacing the example
name/email and home path below. This does not mount your normal Git settings, SSH
keys, or signing keys:

```bash
docker run --rm --user "$(id -u):$(id -g)" \
  --env HOME=/home/agent \
  --mount "type=bind,src=$PWD/.local/home-native,dst=/home/agent" \
  --entrypoint git arke-agent:local config --global user.name "Arke agent"
docker run --rm --user "$(id -u):$(id -g)" \
  --env HOME=/home/agent \
  --mount "type=bind,src=$PWD/.local/home-native,dst=/home/agent" \
  --entrypoint git arke-agent:local config --global user.email "agent@example.com"
```

Check repository-local signing requirements, hooks, and external Git paths before
using an existing checkout. Host virtual environments may also need rebuilding
for the container's Python and filesystem paths. Install dependencies into a
workspace environment; uv's runtime cache lives in the writable agent home.

Host Git credentials and SSH-agent sockets are not supplied. This prevents ordinary
authenticated pushes that rely on them, but it is not a push prohibition: credentials
inside either mounted directory are still accessible, and networking is enabled.
Add a no-push instruction to the profile. Writable `.git` also means changes to hooks
and configuration can affect later Git commands run on the host.

The profile picker and conversation header show **Container** or **Host**. Configure
separate profiles to offer both; shared profiles still require containers, and an
existing conversation cannot switch its saved execution binding.

Owners and users with `arke.agent.shell` can expand **Execution details** and copy
a shell command. Run it on the machine hosting Arke with Docker access. This opens
an ordinary shell beside the agent, sharing its workspace; it does not grant Docker
access through the browser. A worker starts with its first turn and remains available
while idle. Stopping execution removes the container and ends shells inside it;
the checkout and dedicated home persist. Container labels include
`dev.arke.conversation` for identification using Docker tools.

The credential-free deployment CI also installs a locally generated fixture package,
edits/stages/commits files, and verifies the environment and commit survive container
replacement. It uses the production restrictions with networking disabled.

`compose.agent.yml` is a **Claude-only, owner-only** example that contains the whole service and its
native CLI together. For Codex, use the host-supervisor/container-worker deployment above:
Arke applies Codex's external sandbox policy only to workers it starts in restricted
containers. Merely changing the Compose profile to Codex would run its local sandbox
inside Docker, where nested namespace creation can fail. Do not relax Docker's security
settings to accommodate that path.

The whole-service example contains the service relative to the host; it does not separate
agent tools from administration inside that container. Use the host-supervisor/container-worker
setup above for shared access. A remote worker scheduler is not implemented.

## Validation

`make check` installs the optional extras from the lockfile and runs formatting, type checks,
Python tests, and browser tests. Native protocol fixtures and fake adapters exercise ordering,
interruption, authorization, receipts, and recovery without model calls or credentials.

`python -m tests.native_contract --thread` checks the installed CLI versions, Codex
initialization, effective subscription configuration, local thread creation, and Claude SDK
initialization in a fresh repo-local home. It submits no model turn and does not use the owner's login. This checks
protocol compatibility; it does not establish subscription access or model behavior.

`make test-browser` also runs the full HTTP/SSE, browser, and worker lifecycle
scenarios using scripted native processes. It needs no Docker, native login, or
model usage. Run just that integration check with
`uv run --locked --all-extras python -m tests.deployment_ci --local-fixtures`.
This checks application behavior; the container tests still verify isolation.

`make test-deployment` builds `Dockerfile.agent` and runs the deployment CI job locally.
It requires Docker daemon access, the locked Python extras, Node, and Playwright/Chromium
(`make setup-browser`). It covers:

* The installed image's web entry point, authentication, packaged assets and shutdown.
* The boundary probe below, plus native protocol initialization inside that image.
* Actual Claude and Codex tool execution with owner approval, driven by a loopback scripted
  model. The Codex probe denies a command, verifies it did not run, then approves it in a
  second turn using the production external-sandbox policy. These direct native tests use
  test provider configuration; the production adapters retain their subscription-only
  authentication checks.
* Real Claude and Codex discovery and execution of the Arke MCP tools, through the stdio
  server, worker transport and scoped dashboard bus. A random inbox nonce must reach the
  native model and return in a bus reply from the correct managed identity. Only native
  initialization selects the offline test provider; production authentication is unchanged.
  Codex MCP tool confirmations use the owner's allow-once/deny controls. Arbitrary MCP
  elicitation forms and URL prompts are not supported and fail closed.
* Both standalone chat and the dashboard, using real browser HTTP/SSE, session storage,
  container workers and scripted native CLIs. Checks include creation, shared access,
  approvals, interrupt/redirect, held queues, restart without automatic continuation, explicit
  native resume, scoped bus calls, and removal of every worker container.

All native probes and workers have `--network=none`, fresh homes and synthetic state.
The browser talks only to the loopback supervisor. Builds and dependency installation can
download packages; execution needs no vendor keys, subscription tokens, or model spending.
Unlike the older hook-test job, deployment CI does not relax Docker security profiles or
host user-namespace restrictions. Codex delegates sandbox enforcement to the production
Docker boundary using its [external-sandbox protocol](https://learn.chatgpt.com/docs/app-server#command-execution).
The test fails if commands bypass owner approval or fail to execute after approval.

An explicit subscription smoke check is separate:

```bash
uv run --locked --all-extras python -m tests.subscription_smoke claude --cwd /path/to/workspace --use-subscription
uv run --locked --all-extras python -m tests.subscription_smoke codex --cwd /path/to/workspace --use-subscription
```

These commands consume real subscription capacity and write native history. They require an
existing native login. The smoke check verifies a fresh random marker in the response, recall
on a follow-up, and recall after closing and resuming through a fresh adapter. Native approval
and interrupt behavior are covered by the separate browser check below for Codex.

For a real Codex browser lifecycle check, install browser dependencies with
`make setup-browser`, then explicitly opt in:

```bash
uv run --locked --all-extras python -m tests.subscription_web --use-subscription
```

This consumes four native turns. It checks owner approval across a browser reload,
queueing, graceful stop, immediate interruption, fresh-worker and service-restart
recall, and archive/restore. It copies only the existing Codex `auth.json` into a
private temporary directory under `.temp/subscription-web/`, and removes the copy
and test history on exit. It does not change the source native home or use API keys.
Use `--codex-home` to select a different source login or `--model` to select a model.
This check is never invoked by pytest, `make check`, or CI.

To check a real subscription through the production container runner, use a dedicated
native home already signed in as described in the container setup above. Both the workspace
and native home must exist and be separate directories. For example, from a shell with
Docker access, using the shared example's paths:

```bash
uv run --locked --all-extras python -m tests.subscription_smoke codex \
  --cwd .local/home-workspace --container-home .local/home-native \
  --image arke-agent:local --use-subscription
```

This uses the normal restricted worker command, opens a fresh container for resume, and
consumes three real subscription turns. It neither copies credentials nor signs in for you,
and it never pulls an image automatically. It is not part of CI. Passing `--image` without
`--container-home` is rejected to avoid accidentally testing local execution instead.

After building the image, run the deterministic container boundary check:

```bash
uv run --locked --all-extras python -m tests.container_acceptance --image arke-agent:local
```

It uses the production runner flags plus `--network=none`, without a model request. It checks private-state access,
escaping symlinks, process/environment isolation, dropped capabilities, control sockets, and intended workspace
access. Host fixtures stay under this repository's `.temp` directory. This does not establish
that each native CLI's own sandbox works inside the container. Subscription authentication
and real-provider behavior still need a separate, manual acceptance pass. CI does not run
`subscription_smoke` or `test-live`.
The older `test-live` target is an API-billed hook test and does not establish subscription support.

Native contracts used here: [Claude SDK](https://code.claude.com/docs/en/agent-sdk/overview),
[Claude authentication](https://code.claude.com/docs/en/authentication), and
[Codex app-server](https://developers.openai.com/codex/app-server).

## Installing dashboard assets

Standalone chat does not use the dashboard's downloaded libraries. For the full dashboard,
run `make setup-assets`, or use `python -m arke.assets install --directory /chosen/path` from
an installed package. Set `[web].assets_dir` to that same directory (relative to the config
file); absent an override, an explicit `bus_config` supplies its own asset setting. Without
a bus config the default is `.local/web` beside the web config. Downloaded scripts are
protected from shared worker mounts. `make check-assets` verifies downloads without starting
a service, creating keys, or accessing native accounts. See README.md for dependency recipes.

## Managed-service operation and release checks

The [managed systemd example and deployment recipe](examples/systemd/README.md)
cover replacing the existing bus process, preserving hook access, worker-image
updates, stopped backups, and rollback. The original installer still installs the
original bus. No setup command installs the managed unit automatically.

`Launch` contains owner configuration only. Managed execution factories now accept
`(launch, context)`, where `ExecutionContext` carries temporary host callbacks,
protected paths, and failure notification. An embedding factory must call
`context.fail(error)` when its execution becomes unusable, including while idle,
and its `close()` must confirm resource cleanup. The manager pauses on that signal;
it never silently replaces the worker or retries a submitted turn. Native adapters
remain usable independently through their existing turn interface. Only the trusted
worker grants native preauthorization after injecting the reserved service tools.

Production workers bound cleanup on supervisor EOF. Local cleanup terminates the
owned process group; it cannot contain tools deliberately detaching into another
session, simultaneous loss of both owners, or a stuck process outside cooperative
cleanup. Use the service cgroup and container deployment for stronger ownership.
Private subprocess diagnostics are bounded and retained in operator logs on failure,
not appended to shared conversation errors or history.

The deployment CI probe additionally tests actual native delegation tools for both
CLIs in approval and automatic modes. Its parent uses the real service/manager and
native MCP path; child execution is inert in this probe. Separate container/browser
checks exercise actual worker containers. A hard-crash container probe verifies
removal after supervisor death. All these checks use synthetic state and no model
credentials or paid requests.

An additional explicit Codex subscription check uses two existing dedicated native
homes inside this repository:

```bash
uv run --locked --all-extras python -m tests.subscription_delegation \
  --parent-home .local/acceptance-parent-native \
  --child-home .local/acceptance-child-native \
  --image arke-agent:local --use-subscription
```

Prepare both native logins using the container login recipe first. The check does
not sign in or copy credentials. It uses those homes for new test histories, and
removes its temporary service/workspaces afterwards; the native homes remain yours.
It checks image, Docker and login readiness before any model turn, then targets four
Codex turns: parent creation, child result, parent restart/recall, child restart/recall.
The parent stays paused while its child sends mail, avoiding an unintended extra
turn. Browser owner elevation and ordinary tool approvals use the production UI.
Unexpected extra turns fail instead of retrying. This check consumes subscription
capacity and is never part of pytest, Make's ordinary checks, or CI.

## Attachments

The reusable chat supports file selection and pasting images, including file-only messages.
Each file is limited to **10 MB (10,000,000 bytes)**; a message accepts up to ten files.
Uploads finish before the message is sent. Retry an uncertain upload or send using the
same ID. Removing a file from a draft only detaches it; Arke never automatically deletes
completed uploads, abandoned uploads, or partial transfers. There is no total storage quota;
monitor free space. A full disk rejects writes rather than evicting retained attachments.
After CLI uploads finish, `arke send --attach` prints an exact retry command using
`--attachment` IDs. Use that command if the send response is lost: it recovers the same
message even if the original local files have since changed or disappeared.

Original files live at `<web.state_dir>/files/objects/<file-id>`. Set `[web].files_dir`
to use a different disk; paths in a web configuration are relative to that configuration.
Arke creates private directories owned by the service user. An existing files directory
must have mode 0700. Stop the service before moving the entire files directory and
updating its configuration. Keep its existing database with it: IDs and ownership are
recorded in the database, not inferred from filenames.

Uploads are private to their sender and conversation until attached to an accepted
message. After acceptance, readers of that conversation can download them. The browser
fetches files with its normal authentication; access keys never appear in file URLs.
Downloads are inert attachments. Only validated, single-frame PNG, JPEG, and WebP files
(up to 16 million pixels and 8,000 pixels per side) get image previews/native image input. Unsupported or malformed
images remain ordinary files. The optional web installation includes Pillow for validation.

When a turn is dispatched, its files are copied into a private, read-only agent view.
Codex receives local image input and Claude receives image blocks; both also receive the
actual file paths. Generic files are supplied as paths. Claude images above 5 MB are
supplied as files rather than embedded image blocks. A container sees its conversation's
view at `/mnt/arke/attachments`, read-only; it cannot see other conversations or originals.
An owner-local process is trusted and runs as the service user. These mounts do not prevent
agents from copying content into their workspace or retaining it in native history.
Rebuild worker images when deploying the updated supervisor and worker protocol.
Before sending attachments, the supervisor checks worker support and refuses the turn
with a rebuild instruction if the worker is too old. Plain text remains compatible.

Custom frontends use `POST /api/conversations/{cid}/files/{id}?name=FILENAME`
with `Content-Type: application/octet-stream` and raw file bytes; choose 32 lowercase hex
characters for `id`. Exact retries return the existing metadata; different bytes or metadata
under the same ID are rejected. Submit the ordered IDs in `attachments` alongside the
usual `/messages` request. Download with `GET /api/conversations/{cid}/files/{id}`;
`?preview=1` permits validated raster previews. IDs are scoped to this service, not global.
Uploads have a 120-second transfer deadline. Managed tools release cancelled transfers;
expired transfers also release their slots on the next file operation. Partial bytes remain
on disk, consistent with the retention policy.

Back up standalone conversations with:

```bash
python -m arke.maintain --web-config agents.example.toml
```

The snapshot includes every completed upload recorded in the database, including unsent
files, under `files/objects/`, with checksums in the manifest. Interrupted partials and
rebuildable agent views are excluded. Restore while stopped: restore the database archive
as `conversations.sqlite3`, with no old WAL/SHM files beside it, and restore `files/objects`
under the configured files directory. Preserve private directory permissions. Restore keys
and configuration separately. Recovered conversations remain paused.

Bus attachments use the same storage code but belong to the bus and its access rules.
Sharing a private chat file to the bus requires an explicit download and upload; it is
never automatically exposed. Native terminal attachment and Claude Remote Control are
separate features and are not enabled by file uploads.
