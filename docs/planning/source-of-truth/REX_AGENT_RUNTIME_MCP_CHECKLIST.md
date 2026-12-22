# REX Agent Runtime, MCP, Skills, and Self-Extension Checklist

Status: Source-of-truth companion to `REX_Unified_Build_Spec_UPDATED.md` and `REX_ACTIVE_CHECKLIST.md`
Effective: 2026-09-14 owner reprioritization
Canonical design: `docs/superpowers/specs/2026-09-14-agent-runtime-mcp-skills-design.md`
Implementation backlog: `docs/planning/AGENT_RUNTIME_MCP_INTEGRATED_BACKLOG.md`

The [November 27 milestones in section 23](REX_Unified_Build_Spec_UPDATED.md#november-27-intelligence-and-performance-milestones) prioritize verified procedures, executable plans and capability development after their mandatory dependencies. Reuse the existing Agent Runtime, workflow, Forge and MCP acceptance records for those milestones and the later interruption and simulation work. Live policy and verified installed containment remain prerequisites for third-party MCP execution. Forge evaluation, approval and promotion retain separate gates.

## Operating rule

This is not a side project and does not authorize a parallel assistant stack. Every item below extends the existing Rex architecture and inherits all current production-readiness, privacy, security, testing, CI, coordination, and truthfulness gates.

The architect/planner defines contracts and stories. Copied-workspace implementation uses owner-authorized Craft continuation with independent review and exact-revision checks. The frozen live-test worktree remains test-only.

## Existing foundations to preserve

- [x] Canonical `TurnEngine` / `TurnContext` / turn events exist and are shared by supported interfaces.
- [x] Model routing exists and supports request-local route decisions/fallback evidence.
- [x] Canonical `CapabilityRegistry` exists with sealed local security metadata.
- [x] Capability retrieval filters permission, identity, enabled/configured state, health, and risk before ranking.
- [x] `CapabilityGapResolver` exists and already models native/OpenClaw/MCP/OpenAPI/composition/Forge search ordering without granting authority.
- [x] Canonical action lifecycle distinguishes planned/authorized/attempted/completed/verified/unverified/failed/cancelled.
- [x] Credential vault architecture exists; secrets are not supposed to live in prompts/tool metadata.
- [x] User/privacy/memory boundaries and private data roots exist.
- [x] Scheduler/automation/event infrastructure exists and should be adapted, not replaced.
- [x] Dynamic OpenClaw capability sync/reconnect exists as an optional provider.
- [x] Procedural memory requires verified action evidence and rechecks current permissions.
- [x] Basic `rex.skills` registry/loader/router exists, but currently conflates procedural skills and executable handlers.
- [ ] Forge build/promotion/rollback stories are fully implemented and verified. Do not assume planned Forge behavior is live until its existing PRD stories are green.

An operator can check an independently supplied publisher review against an exact quarantined candidate using `python -m rex.forge.offline_review` with `--users-dir`, `--owner`, `--workspace`, `--candidate`, `--publisher-review`, `--publisher-pin`, and `--wheel-dir`. Obtain the review SHA-256 independently of the candidate and wheel bundle. The report includes the sealed digest and individual results for Python source parsing, input schema support, output schema support and the reviewed wheel handoff. The pure Python wheel review checks supported UTF-8 source with the review interpreter after verifying the source bytes against RECORD. A failed compiler check contributes to `invalid_wheel_source_count` and withholds the handoff digest. Exit `0` means those static checks passed. Exit `1` includes the individual verdicts when a check failed or is incomplete. Exit `2` indicates unavailable or unusable review inputs. Candidates stay quarantined. Publisher authentication, installed isolation, evaluation and promotion each require their own evidence.

On Windows, add `--windows-handoff-scratch` with a trusted existing scratch directory to run the inert transfer probe after a passing static review. The probe receives the exact reviewed bytes through private pipes with a stripped environment. It runs within a Windows Job Object and reports the matching digest. A requested probe must verify for exit `0`. The worker only checks bytes, and the job limits address process resources. Candidate execution requires separate filesystem, network and credential confinement evidence.

`dependency_manifest_status` distinguishes an explicit empty dependency list from a missing or unsupported declaration. `wheel_metadata_status_counts` lists the number of wheels in each review category, such as an incompatible Python version or an unsealed requirement. These fields contain only fixed status names and counts.

Use a wheel directory containing exactly the reviewed wheel files. An extra wheel invalidates the review, including when it arrives during review.
Each wheel must match the independent publisher pin before any archive in the batch is inspected. A different hash in the candidate's dependency manifest cannot substitute for that pin.
The offline reviewer caps enumeration of the supplied wheel directory at the existing wheel-set path limit, including entries that are not wheels. A directory over the limit produces no handoff digest.
Literal absolute Python module paths must match the reviewed wheel layout for external imports and the sealed source layout for bundled imports. This applies to `import package.module` and the module path in `from package.module import name`. When a `from` import targets a namespace package, each ordinary name must match a child in the corresponding sealed source or wheel layout, including case. The bundled check also resolves relative module paths using the sealed tree as the import root. A relative import without a package anchor or above that root fails the static check. An unmatched path leaves the candidate quarantined without a handoff digest. The report gives counts for unmatched external and bundled paths. Dynamic imports, attributes and runtime behavior require separate isolated evaluation.

Offline Forge review also accepts `--input-example` and `--output-example` together for local JSON files up to 32 KiB each. It reports a separate verdict for each file against the exact quarantined schema and withholds the transfer digest unless both examples match. A change to either example observed during final readback makes the review unavailable. The report omits example paths and content. These are static schema checks. Executing and evaluating the capability still requires verified isolation.

## A. Canonical AgentDefinition and lifecycle

As of 2026-11-22, `rex/agents` has a versioned definition, owner-private
storage, and an explicit lifecycle transition table. The focused tests
verify schema round-trip, credential field rejection, owner isolation,
malformed stored data, and lifecycle transitions. Originating-principal
policy intersection and workspace authorization now have an internal
implementation with synthetic tests. Production admission and runtime
triggers remain open.

The staged desktop draft reference review compares the configured route with
the saved allowlist. For a match it requests a signed, exact-revision observation
from resident Core. Core uses the existing warm lease state to distinguish a
cold model, a busy model and a resident model ready at the sampling instant.
The observation confers no lifecycle authority. The draft editor is
available in a granted workspace. Validation, approval and activation
remain separate before an agent can run.

Draft reference review, validation and native activation review describe any
saved trigger definitions and notification policy as inactive in the current
private pilot. The desktop receives only a fixed status from the exact draft
revision. Live scheduling, calendar runs and Inbox notices each require their
own approval through Context & Privacy.
The native approval and activation previews read the exact validated or
approved revision through the live Settings visit. If that visit ends before
the dialog opens, AskRex discards the preview. Approval of a validated draft
and reapproval of a revoked revision both check the current configured route,
capability references and private procedure permissions before showing the
confirmation. The write checks them again before saving the decision.

- [x] Define one versioned `AgentDefinition` contract; do not scatter agent config across scheduler, UI, model router, and tool settings.
- [x] Include stable agent ID, name, purpose, owner user, workspace/project scope, instructions, model policy, skills, capability bindings, memory policy, triggers, budgets, approvals, escalation, verification, delegation, retries, notifications, audit policy, lifecycle, version, provenance, timestamps.
- [ ] Agent policy can narrow but never widen originating user/service-principal authority.
- [x] Define fail-closed lifecycle: draft -> validated -> approved -> active -> paused/revoked -> archived, with explicit transition rules.
- [ ] Only active agents accept ordinary triggers/delegations.
- [ ] Privilege/version changes require revalidation; wider authority requires a new security decision.
- [ ] Agent persistence uses canonical data roots and user/workspace ownership rules.
- [ ] Tests cover schema/version migration, invalid references, lifecycle transitions, revocation, and ownership isolation.

## B. Agent Runtime execution

The internal Agent Runtime journals owner/workspace-scoped runs and consumes
terminal events from TurnEngine. Canonical tool execution now rechecks the
live policy for every attempt against the exact configured tool registry.
The internal path supports explicitly bound safe local reads and persists
owner-scoped action IDs. Attempt and wall-time budgets apply to that path.
The internal context builder excludes normal user history, profiles, facts,
follow-ups, and location. Local model generation requires an allowlisted,
already resident Transformers model and enforces request and run token caps.
Pending internal work is cancelled when the definition or workspace grant
changes. Restoring workspace membership permits a fresh run. Earlier work
stays cancelled and withheld results stay private. Trusted Assistant and
trigger adapters still require production integration. Private agent memory,
mutation approvals and other providers remain open. Internal delegation
supports one explicitly allowed child with
no context transfer. It preserves the original owner and workspace, and the
child shares the parent's deadline, tool-attempt, retry and token budgets.

An authenticated resident desktop visit can ask an active agent for the time.
The canonical `time_now` tool requires an allowed clock binding and an
available call budget. Unknown locations return an unavailable reading. A
question without a location uses UTC, so the agent does not read a private
default location. Installed Windows acceptance remains open.

Draft inspection, lifecycle readiness and runtime admission reject saved
escalation and audit policies until the runtime can honor their settings.
Built-in run journaling and required audit records apply to supported runs.

The resident local desktop text turn can rank the names of the owner's exact
linked read-only procedure versions within its existing memory budget. The
current workspace, definition, dependency versions, owner permissions and
agent allow rules must all permit use. Procedure text beyond the name stays
outside the prompt. The link carries no execution authority. Changed authority
can withhold the reply, including after the run journal has settled. Scheduled
and delegated turns do not read these links.

- [ ] Add one canonical Agent Runtime service on top of Rex core, not a second assistant.
- [ ] Interactive, scheduled, event, API, MCP, and delegated invocation all enter the same Agent Runtime and then `TurnEngine`.
- [ ] Extend trusted turn/run provenance with agent/run identifiers without allowing agent identity to replace user identity.
- [ ] Apply model, memory, capability, resource, approval, retry, escalation, and verification policies as request-local overlays.
- [ ] No agent may call an LLM, credential store, memory store, tool executor, or integration behind `TurnEngine`/canonical policy.
- [ ] Pause/revoke/cancellation obey existing mutation truth rules; cancellation is not rollback.
- [ ] Tests prove cross-agent isolation, cross-user isolation, cancellation, retries, resource limits, and verification behavior.

## C. Per-agent capability permissions

The desktop draft reference review lists eligible registered capability
allowances. The owner can remove all allow rules for one named capability
after native confirmation of the exact draft revision. The transaction
preserves deny rules and other capabilities. Validation, approval and
activation remain separate lifecycle steps. An unknown reference stays
flagged and does not prevent removal of a registered allowance. The
unknown ID stays out of the removal choices.

- [ ] Installation/registration of a capability does not grant it to any agent automatically.
- [ ] Support explicit server/provider-level and capability/tool/operation-level bindings.
- [ ] Support `allow`, `deny`, and `require_approval`; deny wins.
- [ ] Effective authority is the intersection of principal, workspace, agent, capability, risk/approval, health, and trust policy.
- [ ] Agent bindings reference canonical capability IDs; do not create one tool registry per agent.
- [ ] Remote descriptions/schemas/results can never lower Rex's local risk, permission, identity, or verification requirements.

## D. Agent memory/workspace isolation

The desktop's Context & Privacy settings list workspaces from the signed-in
profile's agent definitions and existing memberships. A native confirmation
binds each change to the exact workspace and current desktop visit. The
canonical permissions store supplies live membership to Agent Runtime. An
existing membership can be removed even when its definition is unavailable.
When the owner has no workspace, the same settings surface can create the
first private workspace after a native confirmation. The permissions
transaction admits one first grant and allocates no other permissions.
Membership is one input to admission. Agent approval, capability permission,
unattended authority and workspace memory policy are checked separately.
In Agent lifecycle, the owner can review and change private memory access on a
draft. Access is off for new drafts. Native confirmation binds the choice to
the exact draft revision and current desktop visit. Validation, approval and
activation remain separate steps.
Draft reference checks identify unsupported saved private memory settings.
The owner can remove them after reviewing the exact draft in a native dialog.
The repair leaves access off and preserves the private memory snapshot and
workspace membership. An existing supported memory setting uses the normal
access editor.
For an approved, active, paused or revoked agent that uses private memory, the
owner can stop that use without changing its lifecycle state. Native
confirmation binds the exact revision and current visit. The narrowed revision
stops a run that already started, later runs read no private notes, and the
saved notes are kept. Restoring access requires a new draft and approval.
For a granted workspace and an agent already opted in to private memory,
the same settings page can save or clear one short owner-written note.
Native confirmation names the exact agent and workspace. The private
snapshot revision prevents a stale editor from replacing a concurrent
change. The note is eligible only for that agent's local interactive turns.
The desktop checks the live workspace grant before loading the private
agent definition and checks it again before accessing the note.

- [ ] Agent private state is partitioned by owning user + stable agent ID.
- [ ] Workspace-shared data requires explicit user/workspace permission.
- [ ] Cross-agent memory access is denied by default.
- [ ] Delegation transfers explicit bounded context references, not another agent's memory namespace.
- [ ] Agent instructions/memory content are untrusted for authority purposes.
- [ ] Tests cover same-name agents, user isolation, workspace isolation, expired references, and revocation.

## E. Agent triggers and automation

A trusted internal monitor invocation consumes a live PRX-02 owner/source
monitor grant and rechecks it at execution and tool boundaries. Its UTC
trigger occurrence is claimed in the same transaction as the run journal.
Replays reuse no execution authority, including after reopening the journal.
An opt-in Core callback can receive an existing scheduler job under a
bound owner, workspace and agent. Synthetic checks cover replay of an old
scheduler save. If a grant is missing or changes before the claim, the
scheduler preserves the original due time and records a one-minute delay
before rechecking. The delay survives a restart and does not count as a run.
The same retry applies if the run journal fails before returning admission.
The next attempt checks the durable claim and current authority again.
Cancellation after the durable claim advances the schedule as interrupted.
The private run journal retains its cancelled outcome and the occurrence stays claimed.
Orphaned runs are reconciled: each run journal store holds
an OS lock for its holder identity, and a running row becomes `interrupted`
(outcome unknown, no rerun, occurrence stays claimed) only when that lock is
free. Before scheduled recovery and replay lookup, the callback checks the
current registration, monitoring consent, workspace access and exact active
definition. The scheduler rechecks registration and consent after the live
workspace lookup and compares the current definition with the saved digest.
Denial defers the occurrence until authority is restored. Recovery
only changes runs in that workspace and keeps holder evidence needed by other
workspaces. A previously claimed occurrence stays claimed and is settled
without dispatch after access returns. Resident calendar, Inbox, Home light,
repository, timer and file recovery also use the workspace in the reviewed
binding. These event monitors recheck the exact active definition at the
private journal boundary, including after live source and workspace checks.
A changed definition blocks recovery and leaves the previous claim intact.
The definition readback avoids nesting its writer lock with source consent
locks. Holder recovery is tested with a real killed child process.
Context & Privacy offers hourly or daily registration for an active agent
with current workspace membership and a separate unattended monitoring
grant. The native dialog binds the schedule to the current owner visit and
the exact agent definition. A daily schedule binds its local time and IANA
time zone in the native dialog. The scheduler derives UTC occurrences from
that binding, skips a missing local time, and uses the first instant when a
local time repeats. Remove daily schedules through Tasks before rolling back
to a Core version that supports only interval monitors. An older Core refuses
a saved daily binding. A saved schedule appears in Tasks, where the
owner can pause or remove it. Tasks links paused monitors back to Context &
Privacy for an exact confirmation. Resuming requires current workspace and
monitoring grants and starts a future occurrence, skipping missed runs.
When the saved schedule is enabled and Core cannot confirm the current
grant, workspace or exact active definition, Tasks shows Blocked, hides the
next time, and links to Context & Privacy. The owner can still pause or remove
the saved schedule. The Tasks read does not dispatch or change the schedule.
Core rechecks the exact active definition under the writer lock before Tasks
shows the schedule as available.
If an agent definition changes, the old binding cannot run. The owner can
schedule the current active definition through a fresh review in Context &
Privacy. It replaces the stale registration atomically, keeps its cadence, and starts at
a future occurrence. Previous Inbox consent does not carry over.
Context & Privacy can also issue a 24-hour
grant for scheduled monitoring or revoke the owner's current grants for
that source. The control preserves unrelated permissions and respects an
existing pause. Additional trigger types and installed acceptance remain open.

The calendar trigger uses the resident poll for the owner's reviewed named
ICS feed. Context & Privacy requests a fresh native approval for the exact
active agent, workspace, feed, and feed read grant. Earlier review-only
records cannot start runs. The one-time UTC start must fall after approval
and within the last ten minutes. At most one new occurrence per owner can
start on each poll. The runtime rechecks feed, grant, workspace, registration,
and exact agent definition at admission and during the read-only run. The
private journal claims an opaque key and UTC start before execution, so a
restart under the same registration cannot repeat a claimed occurrence.
Each candidate lookup rechecks the current approval, feed and workspace after
recovery. The start window uses the live clock through the journal claim.
A claimed run keeps its own deadline and continues to check live authority.
Calendar event details stay outside agent context. Calendar agent permission
confers no Inbox delivery authority. Clearing it ends future admissions and
retires pending work at the next authority check. Installed acceptance still
requires a disposable feed and an eligible resident local model.
Calendar permissions reads back the approval for the current active agent,
workspace, assigned feed and feed read grant. Agent run history labels
calendar starts from the matching owner and workspace occurrence claim.
The label carries no feed or event details.

The incoming email source has a private, read-only IMAP Inbox observation
path for an exact owner and assigned account. A fresh read-only selection
captures UIDNEXT and UIDVALIDITY. The initial snapshot returns no arrivals.
Later reads inspect at most 100 UID values within the same mailbox
generation. They emit opaque message keys without reading headers or bodies.
An Inbox addition can include a copy, move or append. IMAP metadata alone
cannot distinguish an inbound delivery. The connector needs current owner
consent and the account's owner-scoped vault password. It withholds a result
when the assignment or consent changes. A mailbox review rechecks the current
assignment and credential reference before returning its binding, without
opening the vault or contacting IMAP. Context & Privacy uses a native review
for a 24-hour permission bound to the active agent definition, workspace and
assigned Inbox. The same panel can clear it after mailbox access changes.
The resident poll takes its initial snapshot after the owner grants permission.
The private Agent Runtime journal stores the next position for that approval and
mailbox generation. Inbox observations retain a conservative local time bound
until a scan catches up. Unobserved gaps of ten minutes or more start a fresh
baseline without reporting additions. A pause, renewed approval, or other
unattended permission change also requires a fresh baseline.
The runtime admits at most one new read-only run per owner per poll. It checks
the live registration, mailbox, approval, workspace, definition and freshness
through the journal write. An opaque message key can claim one run per owner,
including across restarts or changes to the selected agent. Mail content stays
outside the trigger and its journal. Installed acceptance with a disposable
IMAP Inbox and an eligible resident local model remains open.

The scheduled agent notification pilot requires a separate native owner
confirmation in Context & Privacy for the exact active schedule and agent
definition. The confirmation names the shared owner Inbox in desktop
Notifications and on paired phones with `notifications.read`. Monitoring
and individual channel grants confer no Inbox delivery authority. The
24-hour grant expires, can be revoked, and is retired when a paused schedule
resumes under a new registration. Before issuing the grant, the save rechecks
the exact active definition under its writer lock. Core publishes a fixed completion notice
for a recorded, observable completed run. It rechecks the occurrence, live
owner and workspace authority, exact definition, and quiet hours under the
Inbox store's write gate and deduplicates by schedule occurrence. Replacing
the workspace grant retires the pending notice. Withheld or failed notice
publication preserves the run outcome without re-execution.
The write gate rechecks monitoring and Inbox consent after the live workspace
read and rechecks workspace access after the registration lookup. It verifies the exact
active definition under the definition writer lock before accepting the notice.
Installed Windows and signed iPhone acceptance remain open.

The timer pilot uses Context & Privacy to review one future timer and one
active private agent. The native dialog identifies the timer, reviewed deadline,
agent and workspace. Changing the timer schedule retires that consent, including
when a pause or an edit brings the deadline back to the same time. Pausing
unattended work clears timer consent, so resuming cannot replay a missed expiry.
The resident
scheduler reads the owner-scoped committed expiry from the timekeeping store.
It admits at most one candidate per poll, within ten minutes of the reviewed
deadline. The existing private journal deduplicates the opaque timer key for
the owner across workspaces and restarts. The run is read-only. The timer name
and delivery target stay outside the agent invocation and run history.
Clear timer agent permission in Context & Privacy before rolling back to a Core
version that cannot read the timer grant. Installed timing, idle resource use,
and native Windows review and recovery remain acceptance tasks.

The Home Assistant pilot polls one exactly approved light for an on/off
transition. Resident Core may retry an interrupted admission when a subsequent
poll confirms the same state and change time under the same consent and poll
registration. The transition must still be within 150 seconds of its original
change time, with no gap of more than 120 seconds between samples. On restart or
loss of a usable observation, the next sample establishes a fresh baseline.
The private run journal deduplicates claims. Installed Windows and authorized
Home Assistant acceptance remain open.

The Windows file pilot uses one owner-confirmed NTFS file under a separately
reviewed private workspace folder. Its one-hour consent and exact source are
stored together in the private unattended grant. Resident Core reads only
attributes in a bounded child, checks live consent and a current agent
definition, and starts with a fresh baseline after interruption. A qualifying
change may start one read-only Agent Runtime run through the private journal.
Settings shows saved permission expiry and lets the owner clear it. Installed
Windows profile compatibility, native dialogs and resource measurements remain
acceptance gates.

The in-process private webhook verifies one exact sender and signing key before
the existing Agent Runtime journal can claim an event. The owner review service
binds the sender to one recipient, private workspace and active agent revision.
Stored enrollment lets the owner revoke the grant and retire its exact vault key
after a restart. Native owner confirmation, private listener placement and
installed resource measurements remain open.

- [ ] Support normalized triggers for schedule, webhook, incoming email, file/repo event, system event, Home Assistant event, monitoring condition, manual request, and authorized agent delegation.
- [ ] Every trigger authenticates/validates source, resolves user/workspace, derives idempotency/correlation identity, and invokes Agent Runtime.
- [ ] No trigger adapter may call the model or tools directly.
- [ ] Reuse existing scheduler/automation/event infrastructure where practical.
- [ ] Define duplicate-delivery, retry, timeout, cancellation, pause, and revocation behavior.

## F. Delegation and agent coordination

- [ ] Define a bounded `DelegationEnvelope` preserving root run, parent run, origin user, source agent, target agent, objective, allowed context refs, budget/deadline, and correlation ID.
- [ ] Target authority is an intersection; delegation can never transfer broader permissions.
- [ ] Credentials are never placed in delegation messages.
- [ ] Memory is never shared implicitly.
- [ ] Add maximum depth, concurrency/budget limits, and cycle detection.
- [ ] Trace all actions/verification back to the originating run/user.
- [ ] Reuse existing Rex task and event concepts for agent coordination.
- [ ] Build and independently review self-extension candidates outside production Agent Runtime.
- [ ] Evaluate A2A only after internal delegation contracts are stable.

## G. MCP client foundation

The internal stdio transport uses the 2026-07-28 per-request protocol for
tool discovery and calls, with handshake compatibility for 2025-11-25,
2025-06-18 and 2025-03-26. Synthetic processes exercise the current profile
and the 2025-11-25 fallback. The client rejects incomplete modern results
and bounds the total catalog size across pages.
[Official MCP stdio specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio).

A review binds a declaration to its owner, launch definition and protocol.
Catalog cards stay disabled and the export set is empty. The stdio
module consumes pipes and has no subprocess launcher. Canonical tool
dispatch reports MCP unavailable until there is a tested OS isolation
boundary and adapter that applies live user, workspace, agent and approval
policy. Numeric-loopback HTTP review supports disabled draft catalogs.
The explicitly selected 2025-11-25 profile can resume an interrupted tools
list stream from a complete event with a bounded header-safe cursor. It
uses the same endpoint, negotiated session, owner review, deadline and
byte limits. An early EOF after a fully framed HTTP chunk can supply a
cursor only. Partial chunks, incomplete trailers and terminal results in
an incomplete reply are refused. Chunked JSON replies and empty acknowledgments
also require complete HTTP framing. A stateless initialization stream can
use the same mechanism when it has a complete safe cursor. The resumed
response must match the initialization request and protocol and carry no
session ID. The current 2026-07-28 profile has no SSE reconnect operation.
Installed HTTPS and IPv6, OAuth, resource and prompt management remain open.
Both HTTP profiles list advertised resource identifiers and prompt names
through the disabled saved-draft review. Discovery shares deadline, byte and
entry limits with listing and checks the owner and workspace before each request
and after the final response. Desktop Settings requires a matching
`server/discover` response for its 2026-07-28 review and displays only tool,
resource and prompt names. Resource content, prompt retrieval and execution
remain gated.
See the official [2025-11-25 transport](
https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
and [2026-07-28 transport](
https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)
and [discovery](
https://modelcontextprotocol.io/specification/2026-07-28/server/discover).

- [ ] Add first-class MCP support independent of OpenClaw.
- [ ] Support standard stdio transport for local subprocess servers.
- [ ] Support standard Streamable HTTP transport for remote/independent servers.
- [ ] Treat older HTTP+SSE as compatibility-only and add it only for a verified need.
- [ ] Perform MCP initialization/version/capability negotiation and persist the negotiated protocol/server metadata.
- [ ] Support tools list/call, resources list/read, and prompts list/get in the first stable slice.
- [ ] Support list-change/resource subscription/logging only when negotiated and useful.
- [ ] Keep roots, sampling, elicitation, and experimental durable tasks opt-in behind explicit policy; do not expose them automatically.
- [ ] MCP tasks must not replace Rex AgentRun, TurnEngine, or approval/verification state.

## H. MCP registry normalization and change control

- [ ] Persist versioned `McpServerDefinition` records without raw secrets.
- [ ] Track transport, owner/workspace, trust/provenance, auth reference, version constraints, health, assigned agents, negotiated metadata, and capability snapshot digest.
- [ ] Normalize executable MCP tools into the canonical `CapabilityRegistry` under stable namespaced IDs.
- [ ] Keep MCP resources/prompts in protocol-specific catalogs linked to the server; existence alone grants no execution authority.
- [ ] Validate metadata/schema before registration.
- [ ] Capability removal disables stale executable entries.
- [ ] Material schema/risk/permission/auth changes become pending review rather than silently widening access.
- [ ] Preserve provenance/version/audit history across updates and rollback.

## I. MCP security and execution

- [ ] Treat all MCP descriptions, schemas, prompts, resources, errors, and outputs as untrusted input unless explicitly trusted.
- [ ] Add strict JSON-RPC/schema validation, bounded payload sizes, timeouts, cancellation, retry and rate/resource controls.
- [ ] Validate arguments against negotiated tool schema before execution.
- [ ] Recheck user/workspace/agent/capability/risk/approval policy at call time.
- [ ] Run MCP mutations through canonical action lifecycle and independent verification where practical.
- [ ] Local stdio servers receive a minimal explicit environment, not all Rex/user process secrets.
- [ ] Filesystem and network scope default closed and are explicitly granted.
- [ ] Add prompt-injection, tool-poisoning, malicious-schema/resource, capability-substitution, cross-user, and cross-agent adversarial tests.
- [ ] An MCP response can never change Rex security policy or self-promote action success.

## J. MCP authentication and credential handling

- [ ] Integrate all MCP credentials with the existing credential vault.
- [ ] Agent/server config stores credential references, never tokens/passwords.
- [ ] Support scoped token/bearer auth as required by configured servers.
- [ ] Implement the current MCP HTTP OAuth profile including protected-resource metadata and authorization-server discovery.
- [ ] Enforce resource/audience binding and prohibit token passthrough to unrelated upstream APIs.
- [ ] Support refresh, revocation, reconnect, and auth-required health states.
- [ ] Scope stored auth material by user + MCP server + authorization server/workspace as required.
- [ ] Redact auth data from logs/audits/model context.

## K. MCP server/export support

- [ ] Default exported Rex MCP capability set is empty.
- [ ] Export only explicit canonical capability adapters with an allowlist/export policy.
- [ ] Map inbound authenticated principal to Rex identity/scopes and re-run canonical authorization for every call.
- [ ] Do not export raw memory stores, credentials, system prompts, policy internals, unrestricted filesystem/shell, or arbitrary agents.
- [ ] Explicit agent invocation exports name the permitted agent/template and invocation scope.
- [ ] Preserve external request -> Agent/Turn/Action/Audit correlation.
- [ ] Non-loopback service exposure requires explicit configuration and appropriate auth/network protections.

## L. Skills and plugin architecture

- [ ] Define versioned non-executable `SkillDefinition` for procedural knowledge, strategy, workflow, and capability dependencies.
- [ ] Skills may require abstract capability interfaces such as `email.read` where compatibility permits.
- [ ] `CapabilityRetriever` resolves abstract needs only after permission/health/risk filtering.
- [ ] Preserve current handler-based skill records through a compatibility adapter, but classify executable handlers as capabilities/plugins rather than procedural skills.
- [ ] Track skill owner/workspace, provenance/trust, version, status, dependencies, and compatibility.
- [ ] Skill content cannot grant permissions or embed raw credentials.
- [ ] Test versioning, dependency resolution, disabled capabilities, provider substitution, and legacy migration.

## M. Controlled self-extension

- [ ] CapabilityGapResolver searches approved installed native/MCP/OpenClaw/skill/composition options before proposing code generation.
- [ ] Non-executable generated skill candidates are versioned and validated before use.
- [ ] Executable generation produces an inactive candidate with manifest, schemas, requested authority, provenance, tests, and documentation.
- [ ] Reuse/complete the existing Forge stories for constrained build/test/security analysis; do not create another builder.
- [ ] Require isolated build and independent review with version-bound evidence before candidate approval.
- [ ] Low-risk read-only candidates may be eligible for policy-controlled promotion only after all automated gates pass.
- [ ] Filesystem/host mutation, shell, network write, messaging, purchases/refunds, secrets, infrastructure/security/account/device control require explicit owner approval unless an existing owner policy authorizes that exact authority class.
- [ ] Promotion/approval is bound to a version/content digest and declared authority.
- [ ] Permission expansion on update requires new approval.
- [ ] Rollback/revocation remains available and auditable.

## N. Capability-development template

- [ ] Provide a simple Rex-approved scaffold/workflow for a new standard MCP capability/tool package.
- [ ] Generated package includes protocol boilerplate, schemas, tests, security policy/permissions, manifest, version/provenance, and README.
- [ ] Prefer standard MCP SDK/contracts over proprietary wrappers.
- [ ] Scaffold output remains inactive until normal verification/promotion.

## O. Resource policy, escalation, and verification

- [ ] Agent policy can cap allowed providers/models, local/cloud preference, cloud spend, tokens, wall time, tool calls, retries, concurrency, and browser/session use.
- [ ] Cost policy never overrides security/privacy/capability requirements.
- [ ] Escalate on insufficient authority, conflicting/low-confidence data, missing capability, higher risk, required approval, ambiguous policy, repeated verification failure, exhausted budget, or required human judgment.
- [ ] Escalation states what happened, what was attempted, relevant evidence/status, why it cannot safely continue, and the minimum next action.
- [ ] Tool call success is never equated with goal completion.

## P. Observability and auditing

- [ ] Add canonical AgentRun/run-ledger projection correlated to Turn/Action identifiers.
- [ ] Track originating user/source, requesting/delegating/target agent, root/parent chain, selected model/provider, bounded resource usage, skills/capabilities, MCP server/version/schema snapshot, decision labels, action/verification state, retries/escalation/cancellation, terminal status/duration.
- [ ] Redact credentials, raw prompts, private memory, and unnecessary raw tool payloads.
- [ ] Support tracing one task through delegated agents and MCP/native/OpenClaw actions.
- [ ] Health distinguishes configured, connected, authenticated, compatible, healthy, degraded, stale, and unavailable states truthfully.

## Q. Templates and management surfaces

The private definition store supports revision-checked draft creation and
editing under the canonical record lock. The desktop workspace bridge
supports editing a draft's name, purpose and instructions in a currently
granted workspace. It loads bounded text only for the selected revision.
Electron main shows the current and proposed field values and binds
confirmation to the owner, exact draft and revision. Saving one field
preserves the other fields. The trusted desktop bridge also archives an
exact draft after native confirmation. It retains the private definition,
removes the draft from editable summaries, and rechecks workspace access
before replacement.
The trusted desktop bridge reviews the exact saved draft against the
canonical capability registry, the owner's fresh read-only procedures
(`proc_<id>@<version>`), and the supported local agent model policy.
An exact linked procedure is available only when the agent also has an
explicit allowance without an approval requirement for every dependency.
It rechecks the revision and workspace before returning status labels.
Inspection, validation, approval, activation and removal check the live desktop
visit and workspace before opening the private procedure snapshot.
An owner can enter one exact private procedure name and review the resolved
version in the native dialog. The link requires a unique fresh read-only
procedure with current owner permissions and explicit draft allowances for
its dependencies. The locked save rechecks the reviewed procedure and exact
draft revision. The agent remains a draft after verified readback.
The same editor can review and remove one stored linked procedure by exact
name, including when current dependencies or permissions prevent its use.
Native confirmation shows the linked version. The locked save rechecks the
owner, current workspace, exact draft and stored name and version match.
It removes just that link and keeps the stored procedure and other references.
An owner can review removal of malformed references and missing exact private
procedure versions from that draft. The native confirmation is bound to the
current draft revision and reviewed group. The write checks the same group
again before replacing the record. Other bindings and all stored procedure versions
are preserved.
The owner can save or remove an inactive manual trigger and an inactive Inbox
notification setting after native confirmation. The bridge saves one setting
on the exact draft revision through the current Settings visit. Older settings
are shown without their contents and can be removed one section at a time.
Live schedules and calendar and Inbox permissions have their own controls in
Context & Privacy.
The model result describes the allowlist and whether the configured local
model route matches it. The bridge can persist an exact draft as validated
after resolving those references under the definition writer lock. A stale
revision, revoked workspace grant or unresolved reference prevents the
transition. The validated record carries no new execution authority.
Settings exposes these draft edits and archival with separate native
confirmation for the exact revision. Both writes use the authenticated
desktop visit through replacement and readback. Rename, duplicate and
archive previews read only the selected editable revision. Pause, resume,
revoke, reapproval and private memory withdrawal also read the selected
revision through the cancellable visit before native confirmation.
Settings also exposes
reference review, validation, approval, resident activation, pause and
revocation. Resume requires a new native confirmation for the paused
revision and the same resident workspace, reference and local model
checks as activation. Existing monitor bindings keep their own exact
definition revision and require separate reauthorization. Broader configuration
editing and installed acceptance remain open. Reapproval of a revoked revision
requires a fresh native decision and current references. Activation remains a
separate step.

- [ ] Agent templates only provide defaults and instantiate ordinary `AgentDefinition` records.
- [ ] No hard-coded runtime special case for Nasteeshirts, research, development, monitoring, personal, marketing, maintenance, security, or content templates.
- [ ] Backend contracts support create/edit/validate/approve/activate/pause/revoke/archive before UI work.
- [ ] CLI/API/config paths use the same backend service and validation rules.
- [ ] Future Electron Agent Manager is a configuration/status client, not an orchestration engine.
- [ ] MCP manager supports add/remove/enable/disable/auth/reconnect/inspect/approve/assign/health/log/provenance/version/risk.
- [ ] Routine management requires no manual YAML/JSON editing, while advanced config remains possible.

## R. Production evidence and quality gates

- [ ] Unit tests cover AgentDefinition, lifecycle, policy intersection, persistence, model/resource policy, memory isolation, triggers, escalation, delegation, verification, and limits.
- [ ] MCP tests cover connection/disconnection, negotiation, tools/resources/prompts, malformed protocol/schema/output, timeout/cancel, auth/OAuth expiry, permission denial/approval, malicious metadata/resources, isolation, registration/update/recovery.
- [ ] Self-extension tests cover gap detection, candidate generation, sandbox, verification, trust levels, approvals, registration, versioning, rollback, and permission expansion.
- [ ] Existing Ruff/Black/mypy/pytest/security/working-tree/packaging/CI gates remain intact.
- [ ] Evidence labels deterministic/mock, local runtime, live-provider, packaged artifact, mobile/device, and physical-hardware proof separately.
- [ ] Documentation reflects implemented state; planned features are never advertised as live.
