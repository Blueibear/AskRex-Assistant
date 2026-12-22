# CLAUDE.md

## Project Overview

AskRex Assistant is a local-first, voice-activated AI companion. It supports wake word detection, speech-to-text, LLM chat, and text-to-speech, with optional integrations for search, messaging, email, calendar, and Home Assistant.

Primary goals:
- reliability
- security by default
- smooth day-to-day usage on Windows 10/11, macOS, and Linux

For canonical product name, package name, CLI alias policy, and banned names see:
**docs/BRANDING.md**

For the authoritative classification of every entry point and UI surface (shippable, developer-only, deprecated, archived, removed) see:
**SURFACE-CLASSIFICATION.md**

## Claude Reference Docs

Some detailed reference material has been moved to separate files to keep this document readable and reduce context size when Claude Code runs.

If deeper reference is required, consult:

- docs/claude/COMMANDS_AND_ENTRYPOINTS.md
- docs/claude/CONFIG_AND_SECURITY.md
- INTEGRATIONS_STATUS.md
- docs/claude/TESTING_AND_QUALITY.md

This file remains the primary control document for:

- architecture rules
- repo conventions
- workflow agreements
- coding and testing rules

## Branch Strategy

The canonical primary branch is **`master`**.

- All PRs must target `master`.
- `claude/**` branches are AI-generated and follow the same PR process.
- The active default-branch ruleset requires the Wheel Contents Smoke Test and an up-to-date base. Do not push directly to the default branch or use automatic merging. Independently verify every applicable CI and security check on the exact PR head before requesting a merge; preserve release and independent-review gates.
- See `CONTRIBUTING.md` for full branching model details.

## Licensing and contributor rights

- Preserve prior MIT grants and separate third-party licenses. New original material is governed by the prospective policy in `LICENSE` and `docs/LICENSING.md`; obtain and verify applicable contributor permission before merge. Do not claim commercial licensing rights for third-party code, models or assets without evidence.

## Final accountability

Follow the final accountability and verification policy in `AGENTS.md` before concluding substantive work. Preserve all project-specific gates and output contracts below.

## Self-Maintenance and AI Maintainer Guardrails

These rules apply to Claude/Codex work today and to any future Rex self-maintenance workflow.

- Never edit, commit, or push code directly to protected `master`. Use an isolated task branch; self-maintenance code changes should also use a dedicated Git worktree so the running known-good checkout remains untouched.
- A machine maintainer identity must use least privilege and repository-specific installation scope. Never use a user's personal GitHub token as Rex's permanent maintainer identity.
- Rex/agents may not increase their own GitHub permissions, expand repository installation scope, remove branch/ruleset protections, bypass required checks, delete the repository, or force-push protected branches.
- Changes that increase assistant authority or weaken a security/verification boundary require explicit owner approval even if normal maintenance is otherwise pre-approved. This includes GitHub App permissions, branch protections, authentication, credential vault, self-maintenance policy, update/rollback logic, verification lifecycle, and removal/weakening of required CI/security gates.
- Per-user privacy and context authority is constitutional. Rex, Claude/Codex, generated skills, OpenClaw capabilities, and developer/self-repair agents may not autonomously widen contextual-use, disclosure, uploaded-document audience/scope, `location_assist`, or person-specific `location_share` interpretations. Changes to those boundaries require the appropriate user/data-owner authorization and cannot be self-approved by Rex; household/admin status does not override another user's location grants.
- Never "fix" a failing maintenance PR by disabling a relevant test, deleting validation, weakening a security rule, or adding a broad ignore unless the story explicitly requires the policy change and the owner approves it.
- Code mutation must use the canonical policy/execution lifecycle. Checking only `decision.allowed` is insufficient when `decision.requires_approval` is true. Approval must be enforced at the actual mutation/merge/deploy boundary.
- `rex.github_policy.GitHubAuthority` is mandatory for GitHub writes: `GitHubService` refuses every write without one (`authority_not_configured`; only no-network `mock_mode` is exempt) and sends it with the evaluated grant's own `credential_ref`. Human approval is never a request string or hash: it is a `rex.github_approvals.GitHubApprovalLedger` record bound to user, repository, operation, branch, canonical argument digest, grant credential, and policy revision, expiring within 30 minutes and consumed once by `authorize_mutation()` at the mutation boundary. Agent restrictions come from the trusted `agent_run_context()`, never a caller flag. No production surface issues approvals yet, so human-gated operations remain `require_approval`. `GitHubService.preview_*` dry runs share each write's argument spec and digest, evaluate current grants and policy, report the binding a human must approve, and never read a credential, contact GitHub, or issue or consume an approval. `rex gh issue-create|pr-create --dry-run [--user ID]` prints that content-free summary and exits 0 allowed, 2 approval required, 1 denied. A real issue or pull request create reports success only after a separate read, made with the same grant credential, returns the same number, title (and branches) and an `https` web URL for that repository and number. A comment is confirmed by reading it back by ID (same body, this issue's API URL and web page). A Contents API commit needs a full commit SHA with an `https` commit page for this repository, and a read of the path at the target branch must return the written blob SHA and exact bytes. A request that may have reached GitHub without that confirmation (read timeout, dropped connection, 5xx, unusable success body or failed read-back) raises `GitHubWriteUnverified`, is audited as `attempted_unverified`, is never retried, and makes the CLI exit 3. Only a connect timeout or a 4xx rejection is a definite failure.
- Self-maintenance outcomes use the same truthful vocabulary as tools: proposed, attempted, completed, verified, failed, blocked, or rolled_back. A green local command alone does not prove a deployed repair.
- Preserve an immutable last-known-good version before activating self-modified code. A candidate is not accepted until post-activation health/functional checks pass; failure must roll back.
- Prefer an existing Rex capability, approved OpenClaw/ClawHub capability, or bounded local skill over modifying Rex core when those options can fully solve the request.
- Generated skills are executable code. They require explicit permission scope, tests, verification behavior for mutations, auditability, and a disable/rollback path before being enabled.
- Routine branch/PR maintenance may eventually be pre-approved, but authority-changing operations remain owner-gated permanently.

## Tech Stack and Conventions

### Language and runtime

Language: Python 3.11

Packaging: pyproject.toml with setuptools backend  
Developer/operator source install: `pip install .`

Current install/runtime compatibility policy:

- End-user install path: packaged Windows Electron installer with managed Python 3.11 Voice runtime
- The managed Voice runtime must bundle and isolated-import the supported wake-word stack (`openwakeword`, `scipy`, `onnxruntime`, and `sklearn`) in addition to STT/TTS audio dependencies; package verification must fail closed if any are missing.
- Developer/operator install path: Python 3.11 and `pip install .`
- The base install includes `tzdata` so IANA city/timezone tools work on Windows, where `zoneinfo` has no OS timezone database.
- Optional GPU and XTTS path: Python 3.11 and `requirements-gpu.txt` with a compatible CUDA 13.2 driver.
- CPU, Docker and managed Electron Voice resolve Torch 2.15.0, TorchVision 0.29.2 and TorchAudio 2.11.1. See `docs/DEPENDENCIES.md` for variant and FFmpeg requirements.
- Transformers policy is `>=5.22.2,<6.0`. The Pipfile lock must be
  resolver-regenerated before it may claim that policy; do not hand-edit
  generated hashes or weaken the dependency audit to cover its current stale
  selection. The supported XTTS package is `coqui-tts==0.28.0`, which imports
  with Transformers 5 without the removed BeamSearchScorer API. Retain the
  legacy shim for older optional installations and the dependency audit gate
  without an ignore for CVE-2026-1839 or PYSEC-2025-217.
  XTTS checkpoints load only with `weights_only=True` plus the explicit
  `rex.tts_utils.REVIEWED_XTTS_GLOBALS` allowlist (XttsConfig, XttsAudioConfig,
  XttsArgs, BaseDatasetConfig). Register current and historical serialized names
  explicitly even when they resolve to the same class. Registration failure
  stops canonical XTTS initialization with `XTTSSafeLoadUnavailable`.
  Transformers 5.24 passes the generation key-value cache as `cache=`, which
  Coqui 0.28's `GPT2InferenceModel.forward` ignores. Both canonical XTTS
  loaders call `rex.tts_utils.apply_xtts_generation_compat()` after the
  safe-globals check; it renames only that keyword and refuses two caches.
  Desktop routed speech handles that failure through its permitted provider
  list. Legacy XTTS can use Edge fallback only with explicit cloud-speech
  consent and a policy that permits cloud speech.
  Desktop voice previews use the shared restricted loader before initializing XTTS.
- Do not claim Python 3.12+ support unless the dependency stack has been validated end-to-end and docs, CI, and package metadata are updated together

Entry points:

- rex -> rex.cli:main  # first-class: primary CLI
- rex-gui -> rex.gui_app:main  # developer-only Flask API/dashboard; not used by Electron
- rex-config -> rex.config:cli  # utility: config inspection and migration
- rex-speak-api -> rex_speak_api:main  # backend service: TTS API with auth and rate limiting
- rex-agent -> rex.computers.agent_server:main  # backend service: optional remote PC control API
- rex-tool-server -> rex.openclaw.tool_server:main  # backend service: OpenClaw tool adapter at /rex/tools/{tool_name}

Mobile API gateway (issue #323) runs via the CLI, not a console script:

- python -m rex mobile-api [--host HOST] [--port PORT]  # authenticated mobile gateway (default 127.0.0.1:8765)
- python -m rex mobile-api --check-runtime             # check separate gateway imports
- python -m rex mobile-api --managed                   # owner-enabled private TLS gateway using shared desktop config
- python -m rex mobile-user create --username NAME      # safe mobile user creation (getpass prompts)

### Core components

API: Flask (Flask-CORS, Flask-Limiter, Flask-Sock for the mobile WebSocket)

GUI: React + Electron under `gui/` is the primary packaged interface. `rex.gui_app` is a developer-only Flask API/dashboard and is not spawned by Electron. Archived Tkinter files are unsupported.

`gui/` uses Tailwind CSS 4 with the `@tailwindcss/postcss` plugin. Rely on its base-layer Preflight reset; unlayered universal margin/padding resets override utility spacing and break the rendered layout. Its stylesheet `src/styles/index.css` imports `tailwindcss` and loads `tailwind.config.ts` through `@config`; the Inter font CSS is imported by `src/renderer/src/main.tsx` so Vite emits packaged font assets. Dependency upgrades must preserve npm audit, typecheck, GUI tests, build, and a real Electron visual/packaged-font smoke check before release.

- `gui/src/pages/SettingsPage.tsx` is a thin Settings category/router facade. Section implementations, controllers, and helpers belong under `gui/src/pages/settings/`; keep each settings module below 1,000 lines and preserve the structural regression in `gui/tests/settingsSections.test.ts`.

Config: Pydantic v2, python-dotenv

STT: OpenAI Whisper (offline)

Wake word: openWakeWord

- openWakeWord models are stream-oriented. Keep Rex capture windows independent from model inference chunks: marked openWakeWord models must be evaluated in 1,280-sample / 80 ms chunks at 16 kHz and aggregate the peak score across the longer capture window. Do not pass an arbitrary one-second frame as one model prediction.
- US-046 wake-word reliability is a deliberate exception to the general no-binary-test-artifacts rule: only `tests/fixtures/wakeword/` may contain the small tracked synthetic WAV corpus. `openwakeword==0.6.0` belongs in the dev extra so the standard CI suite evaluates that corpus with the same detector version used for the tracked report; do not move the full `ml` extra into base CI.
- Lazy optional-dependency caches must follow live module state, not stale test aliases. For openWakeWord, prefer the explicit compatibility alias while it is present, otherwise use `sys.modules`, and refresh the import when neither is live; do not return a cached fake module after monkeypatch teardown.

TTS: Coqui XTTS (voice cloning supported)

Optional TTS:
- edge-tts
- pyttsx3

LLM providers:

- local Transformers
- OpenAI API
- OpenRouter (OpenAI-compatible API with a separate credential and model slug)
- Ollama

Search providers:

- SerpAPI
- Brave
- Google CSE
- DuckDuckGo

Home Assistant safety:

- `lock`, `cover`, `alarm_control_panel`, broad `script.*`, and broad `scene.*` mutations are sensitive and must use the canonical short-lived confirmation-token gate before dispatch. The first unconfirmed call must have no side effect. Keep `automation`, `python_script`, `shell_command`, `update`, and unknown domains fail-closed unless a later reviewed policy explicitly changes them.
- Legacy `HABridge` transcript parsing, `/ha/script`, and model-emitted `[[ha:...]]` syntax must never be an execution bypass. All transcript-origin mutations route through `HAMutationService`; sensitive chat/voice actions require an action-bound short-lived token plus an explicit immediate-next-turn `confirm`; any intervening turn clears the pending confirmation. Model-emitted HA tags are untrusted text and are stripped/suppressed rather than executed. The shared-secret `/ha/script` route may report that confirmation is required but must not expose the confirmation token or dispatch a sensitive script. Negated, interrogative, or fuzzy/substring-only legacy matches must not dispatch a mutation.

### Consumer installation and always-on household voice

The final consumer voice/runtime contract is `docs/architecture/end-user-installation-and-voice-runtime.md`. Implementation status remains authoritative in `PRD-production-readiness.md`; do not promote beta wake-word behavior in user-facing docs merely because the final architecture requires always-on voice.

- The desktop and mobile apps are interaction, setup, status, and control surfaces. They are not Rex runtime lifecycle owners. Closing the Electron window must not be designed to terminate Rex Core or an enabled local Voice Agent.
- The supported consumer installation must converge on one packaged AskRex installer with its managed runtime. Do not require normal end users to install Python, Node.js, Git, clone the repo, create a venv, run terminal startup commands, or edit JSON for supported setup.
- Windows launcher and service-registration executable paths must derive from `$PSScriptRoot` or another canonical absolute install root. Normalize user-supplied roots before constructing venv/service paths, never persist or execute cwd-relative venv Python paths for services, fail closed when the intended interpreter is missing, and preserve correct quoting for paths containing spaces.
- Clean Electron first run must determine setup state before requiring an authenticated user identity. Before setup completes, expose only setup-safe inventory/preview IPC; register identity-bound application IPC only after successful setup and authenticated runtime bootstrap.
- `runtime.background_voice_enabled` is explicit opt-in state. A missing or non-boolean value means disabled; setup may bootstrap persistent background voice only when the user chose to enable it. Do not infer consent from installation, window close, prior preview/device tests, or the existence of voice hardware.
- Persisted setup choices are not voice verification. The setup UI may report voice verified only after the functional wake-detection -> capture -> STT -> canonical TurnEngine -> TTS path completes and the user explicitly confirms audible playback. Packaged CI may verify orchestration with fakes, but physical clean-install/reboot/screenless acceptance remains US-130.
- First-run wake-word persistence must match the canonical Voice Settings shape: update backend, effective keyword/wakeword, and model/embedding paths together, clearing stale alternatives. Do not persist only a display/selection ID when runtime resolution can prefer older fields.
- Setup-safe wake-word inventory/catalog code must remain dependency-free and must not import `rex.wakeword` merely to enumerate built-in choices; importing that audio package can require optional NumPy/audio dependencies that lean installs intentionally omit.
- Use one authoritative Rex Core plus lightweight trusted Rex Room endpoints for multi-room voice. Do not duplicate the full Rex stack independently in every room unless a later owner-approved architecture explicitly supersedes this contract.
- A room endpoint's actual input/output capability must be tested. Never infer that a smart-speaker microphone is programmatically available just because the device contains a microphone.
- Trusted request-origin device/room context may help resolve an unambiguous command, but origin never grants user, Home Assistant, media, memory, or tool authority.
- Reuse canonical `rex.media`, `rex.output_routing`, context, identity, user-profile/voice-identity, Home Assistant action lifecycle, and verification services. Do not create parallel room, speaker, user, permission, or verification stores for the household voice path.
- Always-on listening requires an immediate Pause Listening control, explicit Resume Listening, truthful listening/degraded status, and privacy-safe diagnostics. Do not hide a failed microphone behind a healthy status or log blanket microphone content.
- OpenClaw/ClawHub remain optional capability providers. Core wake-word voice operation must not depend on OpenClaw availability.
- Final completion requires the physical clean-install/reboot/screenless acceptance in US-130. Source-mode tests alone cannot satisfy that release gate.

### Style and quality

- `PRD-production-readiness.md` is the single authoritative tracker for the current integrated production-readiness/Rex 2.0 work. For remaining work, follow its dated `Integrated execution order` rather than raw story file position. Planned Rex 2.0 contracts are not implemented behavior until their individual story is merged and verified.

- `rex.runtime` is the canonical interface-agnostic turn contract layer. `TurnContext` owns immutable validated identity/scope, origin/response mode, monotonic timing/deadline, and authorization snapshot references; `TurnEventStream` owns ordered correlated events and exactly one terminal outcome; `TurnEngine` preserves wrapped return/exception behavior while emitting those events. `Assistant.generate_reply()` and `Assistant.stream_reply()` now share the same TurnEngine-backed routing/cache/context/action/verification/response/history pipeline. Streaming is delivery-only: it releases sentence chunks only after the final response has passed result handling and ResponseBuilder checks. Supported CLI, Electron text/quick-action, canonical voice, authenticated mobile, developer Flask/API, Telegram, Twilio telephony, and MQTT adapters stamp trusted source provenance through `rex.runtime.invocation.turn_invocation`; direct library calls remain `TurnSource.ASSISTANT`. Mobile device provenance may only use the authenticated principal's paired device ID, never renderer/request-supplied authority. Interface adapters remain transport/authentication shells and must not call `LanguageModel` directly.

- `rex.agents` owns only the versioned `AgentDefinition` configuration contract, fail-closed lifecycle transitions, and atomic owner-scoped records beneath `user_data_dir(<owner>)/agents/`. Definitions reject raw secret-bearing fields and do not execute models, tools, MCP transports, credentials, memory, or TurnEngine work. Only a later canonical Agent Runtime may consume an active definition.

- Every `TurnContext` owns exactly one idempotent `TurnCancellation`. `TurnEngine.cancel_turn()` is identity-bound to the validated owner and emits one canonical `cancelled` terminal outcome. Blocking/async model, retrieval, tool/OpenClaw, response-delivery, and TTS boundaries must observe the current turn cancellation and discard stale output. Cancellation is never rollback: once a mutation may have been dispatched, its canonical outcome remains `attempted_unverified` until independent verification proves otherwise.
- `rex.runtime.status` is the sole canonical progressive-status projection. It derives `thinking`, `checking`, `acting`, `verifying`, `speaking`, `done`, `error`, and `cancelled` only from ordered canonical `TurnEvent` records; interface adapters may change presentation but may not invent activity state or business logic. Status wire payloads are content-free (`turn_id`, `sequence`, `status`, `terminal`) and must never include transcript/prompt/memory/credentials/private tool results or user identity. Electron must track concurrent active statuses by turn ID so one terminal event cannot clear another live turn.
- `rex.runtime.warm` is the sole retained-cache lifecycle owner for reusable heavyweight local model/STT/TTS engines. Shared engine use must go through a lease so first-party inference is serialized per component; heavyweight loaders/unloaders must run outside the global bookkeeping lock. `warm_runtime_max_cost_mb` is an approximate retained-cache accounting ceiling, not an exact RSS/VRAM guarantee: over-budget components execute cold rather than becoming unavailable, and eviction only drops Rex-owned cache references plus any explicit unloader. The mutable knowledge base stays a separate process-warm singleton because callers retain/mutate it and its size is not fixed. The first settings-bearing application initialization establishes process-wide warm budget/idle policy; later model/voice wrappers and ordinary component access must not rewrite it. Only the explicit warm-runtime reconfiguration API may replace an established policy. Never store request content, user-specific state, secrets, or private results in the manager. The manager itself must sanitize diagnostic identifiers to content-free hashes before exposure. Optional ML/audio packages remain lazy and must not become base-install requirements merely to support warming.

- `rex.context.cache` is the sole cross-turn cache for deterministic prompt/context artifacts. Private entries require a validated user ID plus explicit `TurnScope.USER` and content-free revisions for identity, policy, permission, selected model, canonical capability state, context-relevant non-secret config, relevant memory/profile content, and prompt-template schema. Missing/ambiguous/mismatched identity or scope must bypass the cache. Household reuse is allowed only through an explicit `TurnScope.HOUSEHOLD` key with no private owner; never infer household sharing from device/session proximity. Do not cache final prompts, current history/messages, tool results, follow-ups, action results, credentials, or mutable authorization state. Cache keys/metrics/logs must never expose raw user IDs or private content; prefer a miss over stale or cross-user context.
- `rex.context.source_policy` is the canonical contextual-use/disclosure metadata layer for connected sources. Source availability, contextual eligibility, audience scope, disclosure policy, and mutation authority remain separate decisions. Private sources require a validated owner and may never be silently promoted to household scope. Integrations deliberately connected by a user may default to that owner's contextual use, while uploads and location retain stricter explicit opt-in rules. Audience scope determines the cache-revision partition: private sources invalidate only their owner's private revision, while household-audience changes invalidate the household revision even when the source retains a specific owner for disclosure/mutation authority. Policy changes contribute only content-free revision tokens to `rex.context.cache`, so revocation invalidates cached artifacts without exposing source content, raw user IDs, or secrets. Filter source authority before retrieving or ranking private content and fail closed on ambiguous ownership or scope.
- `rex.context.location_policy` is the canonical authority boundary for current/recent personal location. Static configured household/default location and IP-derived setup hints are not authenticated personal-location authority. `location_assist` is owner-only private-use consent; person-specific `location_share` is a separate owner-controlled disclosure grant, and household/admin status cannot override either. Denied disclosure must be generic and must not reveal whether location data exists. Location providers may be consulted only after the relevant grant is verified and only for a materially relevant request or enabled proactive rule; permission alone must never start continuous polling. Revocation must invalidate affected content-free source-policy revisions, and generated skills/OpenClaw/self-maintenance cannot widen these grants.
- `rex.context.active` is the sole canonical store for short-lived conversational references such as the current media target or a recently touched timer/alarm. References are owner-scoped, expiring, bounded to scalar IDs/state, and may never retain whole prompts, transcripts, credentials, private provider payloads, or source contents. Source-backed references must recheck current source-policy revisions at read time and disappear on revocation; cross-user references are never candidates. Deterministic follow-up routing may consume an unambiguous reference, but ambiguous references require clarification rather than guessing. Media publishes only verified session state, timekeeping mutations publish only after canonical verification, and failure to retain convenience context must never change the truthful action outcome or bypass mobile structured-action authorization.
- `rex.context.situational` is the sole normalized assembly layer for proactive situational facts, and `rex.proactivity` is the sole deterministic opportunity evaluator. Identity/source policy must be checked before reading private calendar, memory, upload, location, or capability state; every retained fact is a bounded scalar carrying source provenance and observation time. Live/current-info readers such as weather or traffic are lazy and may run only when a concrete evaluator rule materially requires them; an absent trustworthy reader means no candidate, never guessed data. Ordinary proactive candidates require fresh critical facts and the documented benefit/urgency/confidence threshold, then reuse `SuggestionEngine`'s per-user session/dismissal/pending state. Contextual suggestions are ephemeral delivery state: never cache them into stable answers, never append them while Rex is asking a question, never auto-create an automation or execute the suggested action, and never deliver out of turn without a separately authorized route.
- `rex.context.privacy.ContextPrivacyService` is the canonical mutation boundary for context/privacy Settings. Electron, authenticated mobile, OpenClaw, generated skills, self-maintenance, developer-agent callers, device scopes, and household/admin status are transports/caller attributes only and can never substitute for the affected owner/data-owner authorization. `settings.write` permits a paired mobile device to reach the settings surface but does not grant authority over another user's source, upload, `location_assist`, `location_share`, or proactive preference. Mobile OS sensor/notification permissions are likewise capability prerequisites, not Rex contextual/disclosure authority; request sensitive OS permissions just in time for an intentional feature use rather than blanket startup access. Keep contextual-use, upload audience, private location assistance, recipient-specific location disclosure, and proactive assistance as distinct controls. When proactive assistance is disabled, short-circuit before reading any proactive calendar/memory/upload/location/current-info source. Renderer/mobile state may expose only safe metadata needed for controls—never uploaded content, source filesystem paths, credentials, current-location data, or policy internals.
- `rex.knowledge_base` stores uploaded-document privacy metadata with the document: validated owner, `private`/`household` audience, explicit broad-context enablement, disclosure policy, and a content-free policy revision. Legacy unscoped rows migrate to non-selectable `legacy_unassigned` with context disabled; they remain available only through the compatibility explicit-query API until an authenticated owner assigns policy. User/context retrieval must use `search_for_user()`/`list_documents_for_user()` so owner/audience filtering occurs before content scoring or renderer exposure. Preserve stable `upload:<doc_id>` provenance in derived context. Electron upload-policy metadata must never expose document content or source filesystem paths.

- `rex.capabilities.registry.Capability` is the canonical Capability/Tool Card metadata schema. The global `rex.tools.registry.ToolRegistry` binds executable handlers to that same `CapabilityRegistry`; duplicate IDs with divergent metadata fail closed unless a migration explicitly uses `replace=True`. Static source/schema/permission/operation/risk/verification metadata is local authority, while runtime enabled/health evidence may be updated explicitly. OpenClaw compatibility registries adapt remote cards through this authority and may never overwrite an existing local security classification; unknown remote tools default to identity-required sensitive mutations. Capability permissions are descriptive metadata only: current-user authorization is resolved at selection time and rechecked at execution time, with `admin` satisfying declared Rex permissions.
- `rex.openclaw.capability_sync` is the sole dynamic OpenClaw/ClawHub inventory synchronizer. Discovery uses the authenticated loopback Gateway WebSocket control plane with protocol v4 and `operator.read` only, normalizing `tools.catalog`, session-scoped `tools.effective`, and `skills.status` as untrusted data. A catalog entry is executable only with current session-effective evidence; ClawHub skill records remain informational unless OpenClaw exposes a real effective tool ID. Unknown remote tools require validated identity, Rex `openclaw_execute` permission (or `admin`), and sensitive-action confirmation; remote metadata may never weaken local permission/operation/risk/identity/verification authority. Persist a completely validated safe snapshot before atomically projecting canonical metadata and executable bindings; removals/stale failures disable existing bindings instead of deleting audit-visible metadata. Startup, manual refresh, hot refresh, reconnect resync, and executable-handler publication must serialize authority changes against remote dispatch. A retained handler is valid only while it is still the current enabled ToolRegistry binding; snapshot replacement/removal must invalidate older closures. Closed/replaced controllers may not publish late results. Never log or persist the Gateway token, and never allow request-supplied context to choose the privileged OpenClaw session key.
- `rex.openclaw.reconnect` is the canonical OpenClaw connectivity/trust-restoration coordinator. Connectivity recovery alone never restores authority: an outage first marks current remote bindings unavailable, then bounded reconnect/backoff must complete a fresh authenticated US-113 capability resync before dispatch returns to `ready`. Generation/state checks must prevent stale recovery or delayed outage projection from overwriting newer authority, and capability publication must share the reconnect dispatch lock so a hot/manual refresh cannot race a stale handler through a changed snapshot. Health transition events are content-free and must not contain gateway tokens, prompts, tool arguments, private results, credential-bearing URLs, or user content. Dynamic `/tools/invoke` mutations do not retry connection/5xx or malformed post-dispatch outcomes; uncertainty becomes `attempted_unverified` and only an accepted Rex verifier/postcondition may promote it to `verified`. Remote `completed`/`verified` claims are evidence only, never authority. The legacy `ToolBridge.execute_tool()` direct HTTP compatibility path is read-only and uses the same reconnect gate; mutations always enter Rex's canonical policy/lifecycle/verification executor.
- `rex.capabilities.retrieval.CapabilityRetriever` is the canonical capability-selection layer. Filter current-user permissions, identity requirements, explicit enabled/configured state, health, and risk policy before lexical/semantic ranking. Semantic evidence must remain local by default; a missing/broken semantic scorer falls back deterministically to lexical retrieval and never grants authority. Retrieval diagnostics may expose capability IDs, normalized scores, and bounded reason labels only?never raw queries/prompts, user payloads, credentials, memory content, or exception text that may contain them.
- `rex.capabilities.recovery.CapabilityGapResolver` is the non-executing recovery planner used only after ordinary executable capability paths do not produce a result. It searches enabled local, disabled local, OpenClaw/ClawHub, configured MCP candidates, configured OpenAPI candidates, then safe declarative composition before any Forge suggestion. Recovery may explain missing configuration, identity, or permissions, but it never enables, installs, composes, grants authority, or reports success. Candidate health/risk/identity/config/permission state is evaluated before an option is offered; `admin` satisfies declared Rex permissions. A lone generic action verb is not enough to claim a capability match, and Forge may be suggested only for an explicit request to create/build a capability/tool/integration/plugin/skill/provider, always behind confirmation. Electron transports recovery as structured metadata while execution authority remains in canonical tool/action policy.
- `rex.actions.lifecycle` is the canonical action-truth state machine for tools, Home Assistant, OpenClaw, and workflows. Its only states are `planned`, `authorized`, `attempted`, `completed`, `verified`, `unverified`, `failed`, and `cancelled`; invalid or terminal transitions fail closed. `completed` is a truthful success terminal for read-only work, while mutations may be user-facing success only after independent evidence reaches `verified`. A tool/plugin may not self-promote a mutating result by returning `completed` or `verified`; Rex verification remains authoritative. `unverified` is never workflow success. Preserve the immutable plan/action/attempt/verification/audit/user-result correlation chain in adapters and audit evidence, and derive user-facing wording from lifecycle evidence rather than absence of an exception.
- `rex.timekeeping` is the canonical first-class timer/alarm subsystem. `TimekeepingService` alone owns persisted per-user timer/alarm records; `TimekeepingRuntime` alone owns nearest-deadline waiting and restart reconciliation. Timers are not reminders and must never be reimplemented on the reminder service's minute polling loop. Common timer/alarm grammar is deterministic before generic capability retrieval so one stateful command dispatches exactly one of `timekeeping_read` or `timekeeping_manage`; mutations still pass through `ToolExecutionLifecycle` and independent persisted-state verification. Desktop/voice use the shared TurnEngine path; authenticated mobile reads/writes require explicit `tasks.read`/`tasks.write` device scopes and free-form mobile mutation must retain the structured-action authorization boundary. Timer/alarm records may persist an explicit canonical output target; due-event delivery and route explanations resolve that target through `rex.output_routing` rather than bypassing policy or target authority. `timekeeping_manage` creates and renames timers with `unique_name=True`, which refuses, under the service lock, a case-insensitive name already used by one of the same owner's running or paused timers. Alarm creation and edits apply the same rule to the owner's `active` or `ringing` alarms (a disabled alarm keeps `active`), and `edit_alarm` validates the name before changing any field. Older stores may still hold duplicates, so reference resolution keeps failing closed on ambiguity. An ambiguous reference returns a structured non-mutating `failed` outcome carrying an owner-scoped "Which timer do you mean" question, which the exact timekeeping route speaks without a model call; duplicate names get a count instead of an unanswerable list. A bare article ("cancel the timer") names no record, and a follow-up reference whose recorded status is finished never captures a new command.
- `rex.media` is the canonical speaker/room/group/media orchestration layer. `AudioTargetRegistry.resolve()` is the sole authority-aware target resolver; exact stable IDs/names/aliases/unique rooms/groups and trusted request-origin mappings never grant authority by themselves. `MediaService` refreshes dynamic target snapshots before resolution, keeps provider-account selection separate from output-target selection, and routes playback through `media_read`/`media_manage` plus independent state verification. Home Assistant currently exposes verified media transport/volume/mute operations; cached LAN Sonos/Bose discovery is visibility-only unless a reviewed adapter exposes real controls. Persistent groups use stable member IDs and lifecycle-verified CRUD, but must advertise no direct playback capability until a real group execution adapter exists. Apple Music remains a provider/account metadata contract only until real Apple developer credentials and per-user authorization exist.
- `rex.output_routing` is the canonical per-user audio-routing policy layer for spoken responses, timers, alarms, and media. `OutputRoutingService` persists user-owned defaults, conditional day/time rules, quiet-hours behavior, target volume, and explicit fallback modes, and re-resolves every stored target through the current `AudioTargetRegistry` so policy never grants device authority. Explicit one-off targets and timer/alarm record targets override stored defaults; interactive media may prefer the authorized request-origin endpoint; unavailable targets follow the configured fail/ask/named-fallback policy instead of silently rerouting. Media-account selection remains separate from output-target selection: trusted identity may use only that user's linked/default accounts, while unresolved identity may use only the explicitly configured household primary account for ordinary playback and never for private library/profile mutation. Electron and authenticated mobile settings must use the same backend policy state, and routing decision audit data must remain content-free and privacy-safe. Speaker-group CRUD/test-playback UI is a Settings surface over canonical `rex.media` group/target APIs, not a second group store.
- `rex.procedural_memory` is the sole procedural-experience store and is separate from normal `LongTermMemory`. Creation and revalidation require canonical `ActionLifecycleSnapshot` evidence in `verified`; ordinary conversation/memory writes can never create executable procedures. Procedures are declarative capability identifiers plus provenance/policy metadata, never generated code, serialized callables, prompts, secrets, or stored tool arguments. Stored permissions are requirements only and must be rechecked against current grants/capability availability before execution. Mutation or elevated-risk procedures require owner-bound explicit human approval before activation; prohibited procedures never activate. Version/dependency drift, expiry/revalidation deadlines, and repeated non-verified outcomes disable rather than silently execute, while preserving audit history. Private records use `user_data_path`; household scope is explicit and does not grant another user execution/write authority. Electron approval is confirmed in the trusted main process before the memory bridge receives `confirmed=true`.
- `rex.lessons` (innovation C2, `innovations.mistake_lessons`, default off) stores owner-private mistake candidates apart from memory facts and procedural memory. Cases are data-only and evaluated only against existing deterministic boundaries, never model output or generated code. Approval needs owner-confirmed redaction, and only `synthetic` cases may become committed fixtures. See `docs/architecture/mistake-lessons.md`.
- `rex.runtime.friction` (innovation C9, `innovations.friction_report`, default off) reads only `FlightRecorder.owner_traces(owner)` and ranks content-free observations. `rex doctor --friction-report` reads the resident Core through the current signed desktop owner selection. The report requires both innovation flags. Cancellation codes describe the observed source, and a possible retry is a hypothesis. See `docs/architecture/friction-report.md`.
- `rex.suggestions.interruption_budget` (innovation C10) charges each presented contextual suggestion against the owner's daily limit of one or two, gated by that owner's `proactive_assistance` preference (default off; off means a limit of zero). It changes delivery frequency only, never data access, and timers, alarms and urgent notifications never read it. See `docs/architecture/interruption-budget.md`.
- `rex.voice.lexicon` (innovation C6, `innovations.phonetic_lexicon`, default off) holds owner-private heard-form entries applied only to voice turns inside the validated turn. Numbers, negation, credentials, sensitive Home targets, people and ambiguous aliases stay suggestions. The lexicon never enters the prompt. See `docs/architecture/phonetic-lexicon.md`.
- `rex.voice.loop` timer review (innovation C7, `innovations.voice_corrections`, default off) reads back a new timer or a change to one named timer, accepts one explicit slot correction per answer and requires a fresh owner-recognized confirmation. Confirmed text must parse back to the reviewed canonical command and still enters TurnEngine, the timer tool and verification; a correction after dispatch is a new request. See `docs/architecture/voice-corrections.md`.
- `rex.response.two_depth` (innovation C8, `innovations.two_depth_answers`, default off) may speak a verbatim whole-sentence prefix of the verified final text for non-streaming voice replies, including intent shortcut and cached replies. Omitted qualifications or questions force the whole answer. The remainder is memory-only, single-use, expiring and keyed by owner, source and device, and "tell me more" is served inside the ordinary turn. See `docs/architecture/two-depth-answers.md`.
- `rex.response.arithmetic` lets a model reply past the factual-evidence gate only when every sentence is plain arithmetic that exact `Fraction` evaluation reproduces, or a bare result matching the user's own expression. Wrong, rounded, mixed or oversized replies still abstain, turns that require live evidence are unaffected, and nothing is passed to `eval`.
- `tests/speech/test_simulated_voice_turn.py` is the owner voice/resource admission Step C regression: a synthetic 16 kHz WAV through the real `VoiceLoop`, `RoutedDesktopSTT`/`SpeechRouter` Local Only policy and a genuinely constructed `Assistant`, with deterministic speech and model fixtures at the provider boundaries and all outbound connections refused. It is not real XTTS/Whisper, microphone, wake-word or playback evidence.
- `rex.actions.graph` / `rex.actions.graph_executor` are the canonical dependency-ordering layer above that lifecycle. Parallelize only read actions with explicit non-conflicting resource keys and a bounded worker count; absent conflict metadata is conservative and serial, and mutations always serialize. Graph metadata never grants permission, confirmation, operation authority, or verification: live tool metadata and `ToolExecutionLifecycle` are rechecked at dispatch, operation mismatches fail closed, and only an injected trusted confirmation resolver may release a confirmation boundary. Failed, cancelled, or unverified dependencies block descendants; turn cancellation must propagate into parallel workers.
- `rex.actions.plan_approvals.PlanApprovalLedger` is the owner-private, durable, single-use approval record for typed plan steps (PERF-02). An approval binds owner, plan, action ID, tool, exact argument digest and reviewed registration digest, and the canonical tool lifecycle consumes it once through `effect_admission` immediately before the handler. A boolean review callback must not be presented as a durable approval, and no surface may issue approvals for another owner. See `docs/architecture/typed-plans.md`.
- An owner-issued typed plan requires exact review for every mutation, including tools with safe risk metadata. Desktop Chat sends `/plan` to resident Core through a selection-bound Electron main-process bridge. The default-off Windows pilot requires a native review for its one allowed mutation, a bounded default-output volume change. It journals the attempt and reports verification only with matching Windows readback. Keep legacy chat bridges read-only and verify installed desktop and audio behavior separately.
- `rex.background` (US-124) is the canonical Electron-independent Windows background runtime. `RuntimeSupervisor` owns a loopback-only Rex Core process (one canonical `Assistant` behind an authenticated JSON-lines protocol) and a Voice Agent process (the canonical `build_voice_loop()` driven by a `CoreAssistantProxy`, never a second local `Assistant`); Voice Agent restarts do not restart Core, and a Core restart degrades Voice Agent to `core_unavailable` rather than restarting it immediately. Health is the bounded content-free `HealthState`/`ComponentHealth`/`RuntimeHealth` vocabulary only (no transcript, prompt, memory, credential, tool result, or raw user identity), written atomically and readable via `python -m rex.background.cli status` or the developer `rex background status` command. A single-instance file lock rejects a duplicate supervisor; a bounded per-component restart policy fails a repeatedly-crashing component closed as `failed` instead of looping forever. `rex.background.windows_startup` registers one absolute-path `ONLOGON` Task Scheduler entry (never a shell string) so packaged Windows Electron can bootstrap the supervisor detached from the renderer window (`gui/src/main/backgroundRuntime.ts`); closing/quitting Electron must never stop an already-running background runtime. The NSIS uninstaller must request a bounded orderly background stop and remove the AskRex `ONLOGON` task before installed runtime files are deleted; installed-artifact tests must prove the task is present after bootstrap and absent after uninstall. `scripts/verify_electron_package_contents.py` and `scripts/test_installed_electron_artifact.ps1` prove `pythonw.exe`, `rex.background`, and Voice audio/STT dependencies are present in the packaged managed runtime. The installed-artifact smoke first proves the real Electron-launched supervisor remains alive and queryable after the GUI exits, then launches the test-only `scripts/background_lifecycle_harness.py` with packaged `pythonw.exe -I`; that harness imports the real installed `RuntimeSupervisor` and uses the self-contained `scripts/background_lifecycle_fake_child.py` fixture to exercise ready/status/duplicate-start/orderly-stop mechanics without a production arbitrary-script test hook. That packaged-artifact/deterministic-child-fake evidence proves supervisor lifecycle mechanics; it does not prove physical wake-word/microphone/reboot/sign-in behavior, which remains US-130's clean-install/screenless acceptance gate.

- Tests must not write, rewrite, or normalize tracked repository files (including generated reports and fixtures). Generate evidence in memory or temporary paths and compare it with tracked artifacts instead; a test run must leave the working tree unchanged.
- Prefer clear, testable functions over clever code.
- Keep changes small and reviewable.
- Add logging for non-trivial behavior.
- Update or add tests when behavior changes.
- Avoid introducing new heavy dependencies unless clearly justified.

### Security

Never commit secrets.

Desktop secrets (API keys, tokens, passwords) belong in the OS-backed credential
vault (`rex.credential_vault`: Windows DPAPI, macOS Keychain), not in plaintext `.env` or JSON.
Plaintext environment/config reads are disabled by default. Unpackaged
operator and CI runs may explicitly opt in with
`REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK=1`; packaged Electron strips and
rejects that flag. New writes always go through the vault. See "Credential
vault (S4)" below.

Runtime settings belong in:

config/rex_config.json

Electron AI-provider selection uses `models.llm_provider` in this file as the canonical runtime source of truth. The GUI value `local` maps only to runtime `transformers`; do not add a second provider key such as `llm.provider`. Persist provider selection independently from provider-specific model editing so changing providers is not blocked while a model identifier is still blank.

Electron autonomy mode uses `models.autonomy_mode` as its only persisted authority. The single user-facing control belongs under Settings > AI; do not reintroduce `autonomyMode` in System settings or persist duplicate AI/System GUI copies. Legacy duplicate values migrate conservatively, with the more restrictive mode winning when no valid runtime value exists.

Electron local-model discovery is user-initiated main-process IPC over the provider endpoint already stored in canonical runtime config. The renderer may request only the supported discovery kind (`ollama` or `lmstudio`), not an arbitrary fetch URL. Ollama discovery uses configured `ollama.base_url`; LM Studio remains Rex's existing OpenAI-compatible runtime path and discovery uses configured `openai.base_url`. Keep loading, error, successful-empty, and discovered-model states distinct, and never present placeholder/example model names as discovered availability.

First-run setup has no persisted household config to read an endpoint from, so its pre-auth `rex:discoverSetupAiModels` preview IPC (registered by `registerSetupPreviewHandlers()`, never identity-bound) accepts the discovery kind plus the endpoint the wizard already collected, and shares the same bounded `discoverAiModelsAtEndpoint()` validation/parsing core as the post-setup Settings path. Selecting LM Studio in setup requires an explicit discovered-or-typed model; setup must never silently persist the unrelated official-OpenAI default model for a local LM Studio endpoint (TEST-001).

Core config, `.env`, profiles, and persistent data paths must resolve
through `rex.runtime_paths`, not the process working directory. Electron must
launch every Python bridge with `bridgeSpawnOptions()` so development uses the
repository root and packaged builds use Electron `userData`.
Packaged bridge children inherit only the OS profile, temporary directory,
locale and executable lookup inputs listed in `bridgeResolver.ts`. The single
reply chat bridge receives the synthetic artifact smoke marker only when the
parent also specifies an isolated smoke runtime root.

Persistent data is partitioned explicitly:

- `data/household/` for shared service state, authentication, notifications,
  schedules, and conversation-history databases whose rows are user-scoped.
- `data/users/<validated-user-id>/` for private memory and learned autonomy
  preferences/history.

`REX_DATA_DIR` remains a compatibility override for the exact shared-data root.
Managed Electron launches also set `ASKREX_HOUSEHOLD_DATA_DIR` and
`ASKREX_USERS_DATA_DIR`. New persistence code must use `rex.runtime_paths`.
Existing `data/` and `~/.rex` stores migrate with
`scripts/migrate_runtime_data.py`, which is dry-run by default and must never
overwrite conflicts. Never write runtime state beneath `bridge/`, the
application archive, or packaged resources.

#### Desktop user profile authority

- `rex.user_profile_service` is the canonical composition layer for desktop
  profile identity, private preferences, live permissions/role, voice
  enrollment metadata, and avatar metadata.
- Electron profile operations use `bridge/rex_profile_bridge.py` through the
  typed main-process handlers. The renderer never supplies or selects a user
  ID; the immutable authenticated Electron session is authoritative.
- Profile avatars are private user data under
  `data/users/<validated-user-id>/profile/avatar.jpg`. Inputs are bounded,
  validated as JPEG/PNG, normalized, and never exposed as filesystem paths.
- Shared household settings stay outside profile storage and remain managed
  through Settings. Do not duplicate household configuration into profile JSON.
- SMS remains a direct route/backend for compatibility but is intentionally
  absent from primary navigation. Settings has one persistent bottom shortcut,
  not a duplicate scrolling entry.

Desktop Memories saves corrections through the owner-scoped long-term memory
transaction and reports success after matching readback. `rex memory search`
and Desktop Memories show the recorded creation surface for new direct
entries. Older records can have an unrecorded source. A creation-surface label
carries no factual or procedural verification authority.

#### Credential vault (S4)

`rex/credential_vault.py` is the OS-backed desktop credential authority.
Windows uses DPAPI (`win32crypt.CryptProtectData`/`CryptUnprotectData` via
`pywin32`); macOS uses the native Keychain through the `keyring` macOS backend.
Config files only ever hold the vault *key*, never a secret value.

- Two scopes, mirroring the household/private data split above:
  `scope="household"` (installation-wide secrets â€” OpenAI/HA/search keys;
  default, matches pre-vault global behavior) and `scope="user"` + a
  validated `user_id` (bound to one Rex profile, e.g. a personal email
  account `credential_ref`). Windows binds each entry to scope/owner/context with DPAPI entropy. macOS stores the same validated scope/owner/integration/account/slot metadata inside the Keychain item so copied or swapped references fail closed.
- Storage: Windows uses `<household_data_dir()>/credentials/vault.json` or `<user_data_dir(user_id)>/credentials/vault.json`. macOS stores secret payloads in Keychain and keeps only an opaque-reference `keychain-index.json` under the corresponding runtime-data credentials directory.
- `CredentialManager` (`rex/credentials.py`) is vault-only by default. In
  explicit unpackaged legacy/operator mode, process environment and legacy
  config may override the vault. `set_token(..., persist=True)` always writes
  through to the vault and raises `VaultUnavailableError` if unavailable.
- `rex/config.py`'s direct `os.getenv(...)` secret reads for `AppConfig`
  (`HA_TOKEN`, `OPENAI_API_KEY`, etc.) go through `_secret_env_or_vault()`,
  which applies the same vault-only default and explicit legacy-mode policy.
- Electron never performs vault cryptography. `bridge/rex_credential_vault_bridge.py`
  is the only path Electron uses to reach it (stdin/stdout JSON, like every
  other bridge); `gui/src/main/credentialVault.ts` wraps that bridge call.
- Backend selection is fail-closed: Windows uses DPAPI; macOS requires the native `keyring.backends.macOS` Keychain backend; unsupported platforms such as Linux raise `VaultUnavailableError` unless a later reviewed OS-backed backend is added. `InMemoryCredentialVault` exists only for tests and is never selected by a production code path.
- One-time migration of existing plaintext `.env` / `config/credentials.json`
  secrets: `scripts/migrate_credentials_to_vault.py` (dry-run by default; <!-- pragma: allowlist secret -->
  `--apply` verifies the vault write and opaque-reference registry before
  atomically sanitizing the source). It never creates plaintext backups or
  secret-derived output; rollback references remain encrypted in the vault
  with a secret-free recovery journal.

Principles:

- least privilege defaults
- treat all external inputs as untrusted

External inputs include:

- web content
- email
- SMS
- plugin results

## Repository Structure

Top-level directories:

- rex/ â€” main package (CLI, services, workflows, integrations)
- bridge/ â€” canonical Electron stdin/stdout JSON bridge processes (plus integration adapters)
- archived/ â€” retired files kept for reference; not maintained (see `archived/ARCHIVED.md`)
  - `archived/flask_dashboard/tests/` preserves retired Flask-dashboard placeholder tests and is outside pytest's active `tests/` collection.
- scripts/ â€” operational and install scripts (platform scripts in `scripts/install/`)
- plugins/ â€” optional plugins
- config/ â€” application configuration (not secrets)
- Memory/ â€” per-user memory profiles
- tests/ â€” pytest suite
- docs/ â€” documentation
- gui/ â€” React + Electron desktop GUI source

### Root-level `.py` files (27 total)

Active entry points and developer utilities (6):

- rex_loop.py â€” source voice-loop entry point; defaults to Hold-to-Talk/manual activation, with beta wake-word only via `--mode wake-word`
- rex_speak_api.py â€” Flask TTS API with auth and rate limiting
- wsgi.py â€” WSGI entry point for `rex-gui`
- setup.py â€” legacy setuptools stub (packaging via `pyproject.toml`)
- sitecustomize.py â€” Windows UTF-8 encoding fix applied at interpreter start
- conftest.py â€” pytest root conftest (shared fixtures)

Deprecated compatibility shims (4):

- voice_loop.py â€” legacy voice loop helpers (DeprecationWarning; canonical: `rex/voice_loop.py`)
- config.py â€” config shim (re-exports from `rex.config`)
- llm_client.py â€” LLM client shim (re-exports from `rex.llm_client`)
- flask_proxy.py â€” legacy Flask API and proxy; canonical replacement is `rex-gui`; archived copy at `archived/compat_shims/flask_proxy.py`

Bridge compatibility wrappers (17) â€” exec canonical `bridge/<name>.py` in their namespace for test-import compatibility; Electron resolves bridges from `bridge/` directly and does not use these root wrappers:

- rex_chat_bridge.py
- rex_chat_stream_bridge.py
- rex_file_extract_bridge.py
- rex_memories_bridge.py
- rex_reminders_bridge.py
- rex_shopping_list_bridge.py
- rex_speaker_bridge.py
- rex_stt_bridge.py
- rex_tasks_bridge.py
- rex_voice_bridge.py
- rex_voice_enrollment_bridge.py
- rex_voice_sample_bridge.py
- rex_voice_upload_bridge.py
- rex_voices_bridge.py
- rex_wakeword_list_bridge.py
- rex_wakeword_sample_bridge.py
- rex_wakeword_train_bridge.py

### Important subpackages

- rex/commands/ â€” CLI command modules, one per domain (US-REM-027); `rex/cli.py` keeps parser registration, `main()`, and re-exports, and `rex.cli.<name>` remains the import/monkeypatch surface for handlers and service getters
- rex/voice/ â€” voice pipeline modules, one per concern (US-REM-028); `rex/voice_loop.py` is the facade and `rex.voice_loop.<name>` remains the import/monkeypatch surface (settings, lazy importers, sa/sd, pipeline classes)
- rex/tools/execution.py â€” canonical typed tool lifecycle; all registered dispatch must pass availability, argument, identity, permission, risk, confirmation, execution, normalization, independent verification, truthful response, and redacted audit stages. Read-only success is `completed`; mutation success is `verified` only.
- `rex/latency.py` / `rex/rexbench.py` - privacy-safe request timing and p50/p95 aggregation. Timing telemetry must never include prompts, transcripts, user IDs, memory contents, credentials, or tool payloads; see `docs/performance.md`.
- gui/src/main/ - Electron main-process modules, one per concern (US-REM-029); `index.ts` is a thin entrypoint (app lifecycle wiring only), `ipc.ts` aggregates handler registration, IPC handlers live in `gui/src/main/handlers/`, integration credential persistence/rollback lives in `integrationSettingsStorage.ts`, and settings/integration/HA logic lives in `configStore.ts`, `aiSettings.ts`, `voiceSettings.ts`, `settingsDefaults.ts`, `settingsMirror.ts`, `homeAssistant.ts`, `integrationStatus.ts`, `integrationInventory.ts`, `window.ts`
- `gui/src/pages/settings/integrations/` owns the Settings > Integrations controller and focused UI components; keep OpenClaw token handling renderer-blind and route all secret persistence through the main-process vault helpers.
- `gui/src/types/settingsRouting.ts` is the shared parser for Settings deep links such as `#/settings?section=integrations`; invalid or missing sections fail safely to General.
- Installed Electron artifact smoke may override Electron `userData` only when `ASKREX_ARTIFACT_SMOKE=1` and `ASKREX_ARTIFACT_SMOKE_RUNTIME_ROOT` is set; the PowerShell harness must point Python `ASKREX_RUNTIME_DIR` and Electron userData at the same isolated temp runtime root.
- rex/credential_vault.py â€” OS-backed credential vault (Windows DPAPI, macOS Keychain) (S4); see "Credential vault (S4)" above
- rex/email_backends/
- rex/calendar_backends/
- rex/messaging_backends/
- rex/dashboard_store.py
- rex/dashboard/sse.py
- rex/identity.py
- rex/voice_identity/
- rex/computers/
- rex/speech/ — provider-neutral SpeechRouter (S35). `contracts.py` holds the only STT/TTS provider protocols; `policy.py` owns Automatic/Prefer Local/Local Only/Prefer Cloud/Custom ordered-fallback resolution; `router.py` is the single provider-resolution layer shared by the desktop voice loop (`desktop_adapter.py`) and the authenticated mobile gateway (`mobile_adapter.py`); `providers/` adapts the existing Whisper/XTTS/edge-tts/pyttsx3 stack (`native.py`) and the external VoiceStudio HTTP service (`voicestudio.py`); `aliases.py` is the only place AskRex voice identities (`majel`, `james`, `cole`) map to provider voice IDs; `normalize.py` translates legacy speech failures into recoverable provider errors at the wrapper boundary. STT and TTS route independently of each other and of `models.llm_provider`. `speech.enabled` is false by default (unchanged native path, the rollback). Cloud fallback is never silent: a non-local provider requires explicit `allow_cloud`, and Local Only must fail truthfully rather than reach a cloud provider. Providers recognize or synthesize speech only — they never decide identity, authorization, confirmation, action success, or verification, and never bypass TurnEngine. The requested voice is resolved per attempted provider and every result reports the provider that actually produced the audio. Canonical mobile-gateway contract: `docs/voice/S35_MOBILE_GATEWAY_SPEECH_CONTRACT.md`.
- rex/mobile_api/ â€” authenticated mobile API gateway (issue #323): injectable Flask app factory (`app.py`), typed config helpers, idempotent `users.db` migrations (`db.py`), per-device sessions + rotating hashed refresh tokens (`sessions.py`), short-lived access JWTs + request principal (`auth.py`), structured mobile errors (`errors.py`), truthful runtime-aware capabilities (`capabilities.py`), cross-transport `(user_id, message_id)` chat idempotency (`idempotency.py`, `mobile_message_requests` table), canonical Assistant adapter (`chat.py` â€” explicit `active_user_id`, never direct `LanguageModel` calls), canonical snake_case streaming events (`events.py`), first-frame-auth WebSocket protocol via Flask-Sock (`websocket.py`, close codes 4401/4403/4408/4429), STT/TTS adapters reusing the existing Whisper and XTTS/edge-tts/pyttsx3 stacks (`voice.py`), routes under `rex/mobile_api/routes/` (`chat.py`: POST /mobile/chat + SSE /mobile/chat/stream; `voice.py`: /mobile/voice/upload + /mobile/tts/playback; `attachments.py`: POST /mobile/attachments), private short-lived per-conversation attachment storage with content-sniffed validation and retryable expiry cleanup (`attachments.py` module, US-086 slice, truthful `attachments` capability). The public Home Assistant flag stays false while full mobile availability is gated. Paired Home inventory checks live provider availability and uses a retryable 503 for provider failures. Home commands require exact-action approval and real readback. Paired management routes expose notifications, reminders, scheduled tasks, workflow draft titles, Home command outcomes and assistance preferences under their respective read grants. Waiting reviews require both tasks.read and explicit approvals.read. The Inbox approvals route returns paginated, owner-scoped pending draft reviews under approvals.read. Mobile workflow and approval management routes are read-only. `live_voice` stays false. Cross-repo wire contract fixtures live in `tests/mobile_api/contract_vectors.json` (backend-owned, current combined revision `2026-11-30.combined.13` (paired device capability requests and results under `device.capabilities`), built on `2026-11-25.combined.12` (paired Inbox approvals), built on `2026-11-25.combined.11` (paired waiting reviews), built on `2026-11-22.combined.4` (strong-auth v2 signed by a separately enrolled presence key, presence enrollment v1, session `presence`), built on `2026-11-21.combined.3`, which adds gateway-captured strong-auth and Home command responses to `2026-11-21.combined.2` (`http.limits`); built on `2026-11-20.combined.1`: 323.7 session/pairing/attachment/strong-auth additions plus the published S35 speech section `2026-09-16.s35.1`; byte-identical copies at mobile `tests/contract/` and `tests/mobile_api/`). Its `captured_responses` section is generated from the real gateway and verified by `tests/mobile_api/test_contract_vectors.py`; mobile parses it with its production parsers. Check and sync with `python scripts/check_speech_contract_vectors.py [--update-captured] [--mobile-repo PATH [--sync]]`. A voice turn is the conversational `completed`, never an action status.

### Assistant architecture

`Assistant.generate_reply()` and `Assistant.stream_reply()` are canonical TurnEngine entry points over one shared reply pipeline. Identity is validated before the turn begins; all subsequent intent/cache/model routing, context building, action/tool dispatch, result verification, response building, and history recording run inside one correlated turn. Streaming changes only delivery: verified final text is split into ordered sentence chunks before the terminal event. The shared pipeline is:

```
Assistant â†’ TurnEngine â†’ IntentRouter/Cache â†’ ContextBuilder â†’ ActionDispatcher â†’ ResponseBuilder â†’ History â†’ [final text or verified sentence chunks]
```

| Component | Module | Responsibility |
|---|---|---|
| `Assistant` | `rex/assistant.py` | Orchestration, lazy-getter init, session state |
| `ContextBuilder` | `rex/context/builder.py` | Assembles system prompt, chat history, user facts |
| `IntentRouter` | `rex/intent/router.py` | Pre-LLM shortcuts: time/date, greetings, capability queries, pending suggestions |
| `ActionDispatcher` | `rex/actions/dispatcher.py` | Skill invocation, HA routing, tool dispatch, LLM call |
| `ResponseBuilder` | `rex/response/builder.py` | Cache lookup/write, TTS cleaning, followup prompts |

Helper functions extracted from `Assistant`:

- `rex.followup_engine.init_followup_engine(settings, user_id)` â€” initialises the followup engine and returns `(engine, pending_prompt)`.

## Commands

### Install

Create virtual environment.

Windows PowerShell:

python -m venv .venv
.\.venv\Scripts\Activate.ps1

macOS / Linux:

python3 -m venv .venv
source .venv/bin/activate

### Base install

python -m pip install --upgrade pip setuptools wheel
pip install .

### Optional stacks

CPU ML:

pip install -r requirements-cpu.txt

GPU CUDA 13.2:

pip install -r requirements-gpu.txt

Dev tools:

pip install -r requirements-dev.txt

## Run

Health/readiness check:

python -m rex doctor

Lightweight process liveness check (used by the developer-only Docker image):

python -m rex doctor --healthcheck

Docker is developer/operator-only and is not an end-user or supported production deployment path.

Release health gate:

python -m rex doctor --release-gate
python scripts/security_audit.py --release-gate

Deterministic latency baseline (instrumentation/framework evidence only):

```powershell
python scripts/rexbench.py --profile baseline --iterations 20 --output docs/performance/rexbench-baseline.json
```

ModelRouter 2.0 deterministic routing evidence:

```powershell
python scripts/rexbench.py --profile model-routing --iterations 8 --output docs/performance/rexbench-model-routing.json
python scripts/rexbench.py --profile routing-eval --iterations 8
```

`routing-eval` is deterministic/local by default and reads the checked-in provider-fallback corpus. It must not contact live providers. A live provider probe is allowed only through the explicit `--live-provider-eval` opt-in and must remain labeled `live_provider`; CI must never require that flag or a paid provider. Provider reliability diagnostics may expose bounded provider IDs, health state, counters, latency, and cooldown only, never prompts, responses, user identity, exception text, or credentials. Provider candidates must be supplied explicitly in preference order; health tracking never discovers or silently enables a cloud/paid provider.

`deterministic_mock` RexBench results never prove live provider, model, network, audio, or hardware latency is within budget. Use `docs/performance.md` and the final live RexBench release gate for production claims.

Electron identity (required before launch):

rex identify --user <id>

Legacy Electron task/history ownership migration is dry-run first:

python scripts/migrate_electron_data_ownership.py --user <id>
python scripts/migrate_electron_data_ownership.py --user <id> --apply

Credential vault migration (moves plaintext `.env`/`config/credentials.json`
secrets into the OS-backed vault) is dry-run first:

python scripts/migrate_credentials_to_vault.py --scope household --owner household
python scripts/migrate_credentials_to_vault.py --scope household --owner household --apply

Text mode:

python -m rex

Voice mode:

python rex_loop.py --mode hold-to-talk
# beta opt-in only:
python rex_loop.py --mode wake-word

The source CLI defaults to Hold-to-Talk/manual activation and must not initialize the wake-word detector unless `--mode wake-word` is explicitly selected. Electron Hold-to-Talk is the supported production voice path. Canonical voice-stage timing events are documented in `docs/voice_pipeline.md`; preserve those event names and their `session_id`/monotonic timing fields when changing the pipeline. It runs
renderer recording -> persistent managed Whisper STT -> streamed assistant
response -> configured TTS -> selected output-device playback. Preserve
cancellation/barge-in, replay, microphone device-loss fallback, repeated turns,
stage-specific errors, and structured timing events. The Voice-page microphone
selector must route to both Hold-to-Talk and the Python wake-word capture path;
never assume a Chromium device selection automatically changes PortAudio's
default device. Wake-word mode remains beta unless it is verified on physical
audio hardware.

GUI:

rex-gui

TTS API:

python rex_speak_api.py

## Test and Lint

Run tests:

pytest -q

Targeted tests:

pytest -q tests/<file>.py

Skipped-test budget gate (the report must come from the primary CI marker set):

```powershell
pytest -m "not slow and not audio and not gpu" -rs -q | Tee-Object pytest.out
python scripts/check_skip_budget.py pytest.out
```

The runtime budget is `scripts.check_skip_budget.SKIP_BUDGET`. When skips are
removed, lower the budget in the same PR. Never raise it without updating
`docs/testing/SKIPPED-TESTS-INVENTORY.md` with evidence and rationale.

Validate the source-site inventory after adding, removing, or moving any pytest
skip call/decorator:

```powershell
python scripts/check_skip_inventory.py
```

Every inventory row must use one action: `keep`, `fix`, `replace`, or `archive`.
Permanent guards need a written rationale; non-trivial actions need a non-circular
`US-###` follow-up. Update the inventory in the same PR as skip-site changes.

Electron GUI quality gates (run from `gui/`):

```powershell
npm.cmd ci
npm.cmd run lint
npm.cmd run typecheck
npm.cmd test -- --run
npm.cmd run build
npm.cmd audit --audit-level=high
```

The GUI uses the flat ESLint configuration in `gui/eslint.config.mjs`.

Windows Electron distribution (run from `gui/`):

```powershell
npm.cmd run runtime:build   # managed Python 3.11 Voice profile
npm.cmd run dist            # runtime + GUI + NSIS installer
```

Packaged Electron always resolves `resources/python/python.exe`; it must never
fall back to machine Python or a checkout `.venv`. The installer bundles the
AskRex wheel, canonical `bridge/` scripts, pinned Voice dependencies, and
bundled FFmpeg. Validate packages with
`scripts/verify_electron_package_contents.py` and
`scripts/test_installed_electron_artifact.ps1`. Flask and user configuration,
credentials, profiles, memories, transcripts, and logs are forbidden package
contents. Generated runtimes live under ignored `gui/runtime/`.

## Setup and Installation (GPU)

Do not reintroduce GPU extras like:

.[gpu-cu118]
.[gpu-cu121]
.[gpu-cu124]

unless they are fully functional with the required PyTorch index behavior.

GPU installs must remain requirements-file based because CUDA wheels require:

--extra-index-url

Documentation must remain consistent across:

- INSTALL.md
- README.md
- requirements files

## Rules

### Read before writing

Inspect existing modules and patterns before adding new ones.

Do not invent filenames or APIs that do not exist.

### Respect the config split

Secrets â†’ OS-backed credential vault (plaintext only in explicit unpackaged legacy mode)
Runtime configuration â†’ config/rex_config.json

### AppConfig sub-config access pattern

`AppConfig` exposes seven typed sub-config objects. **Always use the nested path** in new code:

| Sub-config | Example field access |
|------------|----------------------|
| `config.audio` | `config.audio.sample_rate`, `config.audio.input_device` |
| `config.voice` | `config.voice.tts_engine`, `config.voice.whisper_device`, `config.voice.wakeword_model` |
| `config.llm` | `config.llm.llm_provider`, `config.llm.model_name`, `config.llm.ollama_url` |
| `config.tools` | `config.tools.tool_timeout`, `config.tools.enabled_tools` |
| `config.integrations` | `config.integrations.home_assistant_base_url`, `config.integrations.openclaw_gateway_url` |
| `config.ui` | `config.ui.gui_port`, `config.ui.gui_host` |
| `config.security` | `config.security.api_key_env`, `config.security.rate_limit_per_minute` |

The mobile gateway adds an eighth typed group, `config.mobile_api`
(`MobileApiConfig`, JSON group `mobile_api` in `config/rex_config.json`):
host/port, token TTLs, body limits, deny-by-default CORS origins,
route-specific rate-limit strings, and `idempotency_retention_hours` (the
retention window for cross-transport chat idempotency records, default 48).
It is canonical nested config with no flat equivalents. The mobile JWT signing secret is vault entry `REX_JWT_SECRET`
(minimum 32 characters; the gateway fails closed without it). See
`docs/mobile/MOBILE_API_SETUP_WINDOWS.md` for setup.

Flat top-level fields (e.g. `config.llm_provider`, `config.tts_voice`) still work but emit
`DeprecationWarning: Use config.<group>.<field> instead`. Migrate call sites to the nested path
when you touch them. Do not add new flat field reads.

### Windows compatibility matters

Avoid dependencies known to fail on Windows unless optional and guarded.

### Keep integrations optional

The following must degrade gracefully if not configured:

- email
- calendar
- SMS
- MQTT
- Home Assistant
- web search

Current-news/current-info requests must never fall through to an ungrounded LLM answer. Detect explicit live-news intent before generation, require an actually usable Web Search provider, execute search through the pre-LLM tool dispatcher, and fail closed if search is unavailable or returns no verified result. Do not claim a Settings UI path that does not exist; current Web Search setup authority is `search.providers` plus the credential/config guidance in `docs/configuration.md`.

Integration readiness uses the shared state vocabulary in `rex/integration_state.py` and
`gui/src/types/ipc.ts`: unavailable, unconfigured, configured, reachable, authenticated,
degraded, read-only, write-capable, write-tested, and verified. Credentials alone mean
`configured`, never connected or authenticated. Use `rex integrations` for the CLI inventory;
`rex doctor` includes the same evidence without making live-provider claims.

### Do not add network exposure by default

Anything that binds to a port must:

- be authenticated
- be rate limited

Prefer localhost binding.

## Working Agreements for Claude Code

If requirements are ambiguous:

- propose a safe default
- explain briefly

When modifying files:

- output the full updated file
- not a partial diff

Outputs must:

- be paste ready
- contain no invisible characters

Use Conventional Commits for every commit and PR title.

## Code Output Rules

- Never output truncated code.
- Never use placeholders like "..."
- If a file changes, output the entire updated file.
- Prefer correct, complete implementations over minimal ones.
- Use appropriate data structures and algorithms â€” don't brute-force what has a known better solution.
- When fixing a bug, fix the root cause, not the symptom.
- If something I asked for requires error handling or validation to work reliably, include it without asking.

Do not claim something is implemented unless the code shown fully implements it.

## Workflow Feedback Loop

If Codex or a human reviewer modifies Claude output due to a recurring mistake:

Add a short rule here that would have prevented the mistake.

### Learned rules

- When lazy-importing a module that triggers side-effect imports (e.g. TTS importing from transformers), use `find_spec()` to check availability and apply any compatibility shims BEFORE calling `import_module()`. Never use `_import_optional()` for the availability check if it triggers the full import chain.
- The root-level `voice_loop.py` and `rex/voice_loop.py` are two separate implementations. `rex/voice_loop.py` is the **canonical** implementation: `rex_loop.py` imports `build_voice_loop` from `rex.voice_loop` (the package). Root `voice_loop.py` is a legacy file kept only for `AsyncRexAssistant` backward-compat re-exports. Changes to root `voice_loop.py` do NOT affect the CLI voice loop startup path.
- `AppConfig.whisper_device` defaults to `"auto"`. When device is `"auto"`, resolve to `"cuda"` or `"cpu"` at model load time using `torch.cuda.is_available()`.
- The voice loop must use `Assistant.generate_reply()` (which includes tool routing and system context injection) rather than calling `LanguageModel.generate()` directly. Direct LLM calls bypass time/weather tools and produce hallucinated answers for factual questions.
- Never dispatch a mutating canonical tool by calling its handler directly. Use `ToolDispatcher.dispatch()` / `ToolExecutionLifecycle`; HTTP acceptance or a returned object is `attempted_unverified` until an independent verifier succeeds.
- The canonical wake-word implementation is `rex/wakeword/` (`rex.wakeword.utils`, `rex.wakeword.listener`). Root-level `wakeword_utils.py` and `wakeword_listener.py` were stale re-exports and have been deleted. Use `rex.wakeword_utils` (package shim) or `rex.wakeword.utils` directly.
- Direct Ruff and Black installations in CI must use the same revisions as `.pre-commit-config.yaml`; never install unpinned formatters in a required check.
- The repository dependency security gate must audit the local project explicitly with `pip-audit --strict .`; a bare `pip-audit` audits the runner environment and is not an acceptable project gate.
- Python releases use `release-please-config.json` plus `.release-please-manifest.json` with the `python` release strategy. Keep the manifest and `pyproject.toml` package version synchronized.
- Session/user state on long-lived components wired into `Assistant` (engines, caches, in-memory logs) must be keyed by `user_id` in a dict, never held as plain instance attributes â€” one `Assistant` serves multiple identified users, and each request's identity is resolved once (`_resolve_request_user_id`) and passed explicitly as a function argument to every component. Never propagate a request identity by mutating `self._user_id`: shared mutable identity races across overlapping requests. Mirror the `FollowupEngine`/`SuggestionEngine` pattern: every stateful public method takes an explicit `user_id`, validates it via `rex.identity.validate_user_id`, and fails closed (no-op, never a default-user fallback) on missing or invalid identity.
- User IDs are authorization keys, not display strings. Validate them with `rex.identity.validate_user_id` before any path, cache, credential, database, or event access; never sanitize an invalid user ID into a valid one.
- `Assistant` never invents an identity. `Assistant()` is an explicitly unbound instance: it does not assign `"default"`, does not inherit `settings.user_id`, and performs no user-scoped reads or writes at construction (no history preload, no follow-up session, no per-user cache/credential access). Private operations (intent shortcuts, cache lookup, greetings and other early returns, history, context, tool/action dispatch, streaming, completion recording) require an explicit validated identity â€” the bound constructor `user_id` or a per-request `active_user_id` â€” and fail closed with `rex.assistant_errors.IdentityRequiredError` otherwise. `user_id="default"` is a valid explicit profile selection only, never an automatic fallback. First-party single-user entrypoints resolve their profile outside `Assistant` via `rex.identity.resolve_entrypoint_user_id(settings, explicit_user=...)` and pass it to `Assistant(user_id=...)`.
- Vault (`rex.credential_vault`) failures fail closed. Read paths return an absent credential only when the vault is unavailable; corrupt schema, metadata, scope, account, slot, owner, or reference data raises. Plaintext config/environment is consulted only when explicit legacy mode is enabled outside packaged Electron. Write paths propagate vault, readback, registry, and mirror failures so the GUI cannot report false success.
- An Electron `ipcMain.handle` callback returning `{ ok: true, someList: buildX() }` where `buildX()` is `async` is a silent bug, not a type error: TypeScript happily infers the handler's return type around a nested `Promise`, but the renderer receives an unresolved promise instead of the array. `tsc --noEmit` will not catch this â€” grep every call site of a function you just made `async` and confirm each one added `await`, don't rely on the type checker alone.

- The desktop Notifications page reads and marks only the authenticated session owner's rows in the canonical `rex.notifications.NotificationStore` through `bridge/rex_notifications_bridge.py`. Never seed sample notifications in the Electron main process, and show a failed read as unavailable rather than as an empty inbox. Records carry no action URLs until a verified notification action protocol exists.
- The desktop window uses Chromium sandboxing and context isolation with Node integration disabled. The built preload must `require` only `electron` and exposes only the typed `window.rex` API through `contextBridge`. It exposes nothing when context isolation is off. Never expose `@electron-toolkit/preload`'s `electronAPI`, a generic `ipcRenderer`, or `process`/`process.env` to the renderer. Add a narrow typed method instead.
- `gui/src/main/window.ts` keeps the main window on the trusted renderer: `will-navigate` to any other page is cancelled because the preload API is exposed to whatever page the window shows, and only plain `https:` links without embedded credentials may reach `shell.openExternal`.
- Always-on Voice Agent diagnostics are content-free infrastructure evidence. Never log raw transcripts, generated replies/tool payloads, voice-resolved user IDs, endpoint addresses/paths, credentials, private memory, or raw exception/traceback text. Log bounded event/stage metadata, character counts, and `type(exc).__name__`-style error codes instead; keep sanitized actionable user guidance in the user-facing result/state rather than the background log.

## OpenClaw Migration Status

Rex integrates with OpenClaw over HTTP (not as a Python package). Key facts:

- OpenClaw is experimental/off by default. `use_openclaw_tools` defaults to `False`; enabling the gateway-backed tool path requires a valid HTTP(S) gateway URL plus `OPENCLAW_GATEWAY_TOKEN`, and incomplete enabled configuration fails closed. The legacy `use_openclaw_voice_backend` flag also defaults to `False` but is ignored by the canonical voice loop.
- Gateway health is explicit: `/healthz` may establish reachability only. It does not prove authentication or tool capability.

- Phase 8 (HTTP integration) is complete. All `find_spec("openclaw")` / `import openclaw` stubs have been removed and replaced with HTTP client calls.
- OpenClaw adapters live in `rex/openclaw/`: `agent.py`, `tool_bridge.py`, `event_bridge.py`, `browser_bridge.py`, `voice_bridge.py`, `http_client.py`, `tool_server.py`, and tool handlers under `rex/openclaw/tools/`.
- HTTP client: `rex/openclaw/http_client.py` (`OpenClawClient`) handles auth, retries, timeouts for all gateway calls. Singleton via `get_openclaw_client(config)`.
- Config fields: `openclaw_gateway_url`, `openclaw_gateway_timeout`, `openclaw_gateway_max_retries` in `AppConfig`; `OPENCLAW_GATEWAY_TOKEN` in the credential vault.
- Legacy compatibility flag `use_openclaw_voice_backend` in `AppConfig` (config path: `openclaw.use_voice_backend`) no longer replaces the canonical voice Assistant. The supported voice loop always keeps the TurnEngine-backed `Assistant`; if this legacy flag is true it is ignored with a warning. `VoiceBridge` remains available only as an explicit compatibility/developer adapter, while OpenClaw is treated as an external capability provider.
- Feature flag `use_openclaw_tools` in `AppConfig` (config path: `openclaw.use_tools`): when True, `ToolBridge.execute_tool()` dispatches to OpenClaw's `/tools/invoke`; 404 uses the local tool, while connection/auth/429/5xx failures fall back locally with a structured warning after bounded retries. A 403 remains a hard policy denial.
- Tool server: `rex/openclaw/tool_server.py` exposes Rex tools at `/rex/tools/{tool_name}` for OpenClaw channels. Entry point: `rex-tool-server`.
- All `# OPENCLAW-REPLACE` modules from Phases 5-7 have been retired (deleted).
- Migration contracts (Protocol types) live in `rex/contracts/`.
- Pre-retirement audit tests live in `tests/test_retirement_check_*.py`.

## Maintenance Rules for CLAUDE.md

Update this file when:

- commands change
- project structure changes
- dependencies change
- environment variables change
- integrations change

Do not update this file for formatting only changes.

## Lint Preflight

Before pushing code:

BASE_REF="master"
git fetch origin "$BASE_REF"

files=$(git diff --name-only "origin/$BASE_REF...HEAD" -- '*.py')

ruff check --fix $files
ruff check $files
black $files
black --check --diff $files

Both Ruff and Black must pass.

## Authoritative Product Planning

For product scope, delivery order, and non-negotiable behavior, read these before planning or implementation work:

- `docs/planning/source-of-truth/REX_Unified_Build_Spec_UPDATED.md`
- `docs/planning/source-of-truth/REX_ACTIVE_CHECKLIST.md`
- `docs/architecture/end-user-installation-and-voice-runtime.md`
- `docs/planning/TEAM_LEAD_OPERATING_RULES.md`

The first two files are the product sources of truth. The architecture file is the canonical final consumer installation/always-on household voice contract; current implementation/release status remains governed by `PRD-production-readiness.md`. Other PRDs are supporting history and feature inputs only. Do not mark a feature complete from a checklist alone; verify current code, tests, packaged behavior, and user-visible truth.

#### Mobile device pairing authority (S5)

- `rex/mobile_api/pairing.py`, `device_proof.py`, and `grants.py` implement the desktop-owned P-256 pairing authority.
- Password login never creates a device grant. The mobile HTTP API exposes only proof submission and private-token status polling; challenge creation, approval, denial, listing, and revocation remain local Electron IPC operations through `bridge/rex_pairing_bridge.py`.
- Challenges expire after 120 seconds and are single-use. The v2 proof transcript binds desktop ID, challenge/nonce, canonical public key, user, scopes, one-time code, advertised HTTPS URL, certificate fingerprint, and SPKI pins.
- Persisted grants are immutable/versioned, expiring, revocable, and audited.
- S6 session enforcement lives in `rex/mobile_api/authorization.py`, `auth.py`, and `sessions.py`. Password login is bootstrap-only with zero scopes. Device activation requires a short-lived P-256 proof challenge and atomically replaces/revokes the bootstrap session family.
- Never authorize from JWT/client-supplied scopes or device metadata. Every request/refresh must resolve the current device, latest grant version, desktop/user binding, scopes, expiry, and revocation from SQLite. Long-lived SSE/WS output must revalidate while streaming.
- Mobile authorization is the intersection of the immutable device grant and live Rex user permissions. Home scopes require `ha_control` or `admin`; approval responses require `admin`. Permission metadata or capability tags must never widen authority.
- Device revocation and grant supersession revoke all bound sessions and refresh families. Existing device keys cannot be reassigned across Rex users.
- Pairing key possession is not strong authentication. Never stamp `strong_auth_at` during pairing/session activation.
- S8 (`rex/mobile_api/strong_auth.py`, `routes/strong_auth.py`, `routes/home.py`, `presence.py`): strong-auth v2 verifies only a separately enrolled presence key (Secure Enclave key whose use requires user presence; enrolled with dual-key proof and approved on the desktop bridge), never the prompt-free pairing key; devices without an active presence key get `PRESENCE_ENROLLMENT_REQUIRED`, rotation/revocation/legacy v1 rows fail closed, and no setting may re-enable v1. High/critical mobile actions require a short-lived P-256 presence-key assertion bound to the exact canonical action hash, authenticated session/user, paired device, immutable grant/version, desktop ID, server-owned risk level, scope, nonce, and expiry. Verification issues a second short-lived approval ID that is consumed atomically once at the actual execution boundary. A recent biometric timestamp, client risk label, or reused approval never authorizes another action. Home Assistant mobile commands return `verified`, `attempted_unverified`, `denied`, or `failed` truthfully; approval consumption does not imply the action succeeded. Physical Face ID/passcode and iPhone integration remain mobile-repo/hardware gates.
- S7 (`rex/mobile_api/tls.py`): any non-loopback mobile API bind always requires usable TLS; `mobile_api.require_tls` only opts a *loopback* bind into TLS for local testing and cannot weaken the non-loopback boundary. `MobileApiServices.build()` provisions or reuses one long-lived self-signed P-256 certificate under `<household_data_dir>/mobile_tls/` and fails closed with `MobileTlsConfigurationError` when material cannot be generated or loaded. The advertised HTTPS URL, SHA-256 certificate fingerprint, and SPKI pins are included in every pairing QR payload, signed by pairing proof transcript v2, returned by approved `/mobile/pairing/status`, and persisted immutably on device/grant records. `create_mobile_app()` independently refuses a TLS-required injected service container without material, and a TLS-owned app rejects plaintext requests with `TLS_REQUIRED`. `POST /mobile/auth/activate-device` fails closed (`PAIRING_INVALID`) when the current gateway-owned transport binding differs from the approved device/grant binding (rotated/reset certificate, changed endpoint, or a pre-S7 unbound legacy device). Loopback-only development remains unaffected unless explicitly opted into TLS. Actual client-side pin validation and physical LAN/phone hardware validation live in the separate mobile repo and are not implemented or exercised here.
- US-088 public-ingress rule: `askrex.app` may front only the dedicated `rex.mobile_api` contract through an explicit path allowlist and loopback-only origin; never proxy `rex.gui_app`, `/api/*`, the computer agent, TTS service, OpenClaw tool server, secrets, or arbitrary localhost services. Current S7 self-signed LAN pinning must not be bypassed for a tunnel: public pairing stays disabled until a versioned `https://askrex.app` WebPKI transport-binding mode, trusted-proxy handling, deployment-appropriate rate limiting, and public-topology tests exist. OpenClaw remains optional and cannot widen mobile authority. See `docs/mobile/MOBILE_API_THREAT_MODEL.md`, `docs/mobile/EXTERNAL_SURFACE_CLASSIFICATION.md`, and `docs/mobile/ASKREX_APP_GATEWAY.md`.
- See `docs/mobile/DEVICE_PAIRING.md`, `docs/mobile/STRONG_AUTH.md`, `docs/mobile/MOBILE_API_SETUP_WINDOWS.md`, `tests/mobile_api/test_pairing.py`, `tests/mobile_api/test_grant_enforcement.py`, `tests/mobile_api/test_strong_auth.py`, `tests/mobile_api/test_home_strong_auth.py`, `tests/mobile_api/test_tls.py`, and `tests/mobile_api/test_transport_binding.py`.

## Cross-Instance Coordination

AskRex desktop/backend, mobile, and live testing share an external coordination directory at:

`C:\Users\<user>\rex-ai-test\askrex-coordination`

Before each work cycle, before starting a cross-repo contract change, and at the end of each task/commit/checkpoint:

1. Read `PROTOCOL.md`.
2. Run `scripts\check-coordination.ps1 -Role backend`.
3. Read new files in `mailbox\backend\`.
4. Review open issues owned by `backend` or `both`.
5. Send cross-repo API/schema/identity changes to `mailbox\mobile\` before mobile depends on them.
6. Send live UI/hardware retest requests to `mailbox\testing\`.

Do not edit the mobile repository to resolve a mobile-owned issue unless the owner explicitly reassigns that work. Do not modify the frozen `rex-ai-pc-test` worktree.

Development may mark a live-test issue `fixed-needs-retest`, but only the testing role may mark it `verified` after the real UI/device path is retested. Never place credentials, private conversation content, or secrets in coordination files.
