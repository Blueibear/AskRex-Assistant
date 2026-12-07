# Typed bounded plans (PERF-02 slice)

Status: the copied Windows desktop has a default-off TurnEngine pilot for CPU
and memory reads and one reviewed system volume change per resident request.
The private desktop Agent Runtime also admits a read-only clock template.
Installed acceptance is pending.

## Desktop pilot

With `innovations.typed_plans` set to JSON `true`, a configured local Transformers
model folder with safetensors weights, and `computer_control` permission, enter
`/plan Check CPU and memory usage` in desktop chat. The Chat screen sends the
objective through a typed Electron request to resident Core, without attachments
or normal chat history. Electron binds the request to the persisted owner
selection from the authenticated desktop session. Core checks that selection before model
work, at dispatch and before returning a result. The pilot offers CPU and memory
reads with empty arguments. On Windows, the resident entry also accepts a
`/plan Set my volume to 42 percent` request. Only `set_volume` with one integer
level from 0 through 100 can be presented for mutation review. It adjusts the
default Windows output only after exact owner confirmation. The review shows
the expected level and separate Windows readback, with a ten-second timeout
for that read. The owner-private plan journal records the attempt before
dispatch. Verification requires both the setter's observation and the separate
readback to match the approved level. A
missing or differing readback remains unverified. Legacy chat bridges retain
their CPU and memory read scope. The pilot uses local model files. It does
not open ordinary chat history or load chat plugins. Changing the active owner
selection cancels the turn. A missing persisted selection requires resolving the
desktop owner before the command can run.

If the local model returns malformed JSON, the pilot can request the format once
more under the same owner and tool access. The repair prompt omits the rejected
answer. A rejected capability or an attempted step ends the plan without invoking
the model again.

Use `/plan history` in the Windows desktop Chat when you need to check what Rex
recorded. The current owner with `computer_control` or `admin` can see up to ten
recorded step outcomes, with a UTC timestamp and a short reference shared by
steps in the same plan. A claimed step without a settled result is reported as
attempted unverified. Check the device state before requesting another change.
The history command reads the journal without executing a plan, running a model
or reopening a review.

Use `/plan resume <reference>` with a reference from that history to recheck the
saved plan. Core uses the current owner's recent records and the same desktop
tool scope. It does not call a model. If a reading changed, Core evaluates the
saved branches and conditions once using the fresh result. Any newly eligible
write still needs its own exact review. A previous verified result stays in the
journal even if the same step is currently blocked. An unresolved write prevents
further writes on that plan until the owner can check what happened.

## Owner entry and setting

`rex/actions/typed_plan_service.run_typed_plan` is the model-proposed plan entry. It returns
`disabled` and makes no model call unless the owner set `innovations.typed_plans` to
JSON `true` (any other value stays off). It then requires a valid explicit owner
identity from the trusted caller and asks the model exactly once. It presents a
bounded list of tools the owner can use, then checks the same tool descriptions
and available permissions again before compiling. A plan that names a tool outside
that list or whose effect changed during generation dispatches nothing. A rejected
or unparseable answer dispatches nothing. A model error is reported once and never
retried; turn cancellation propagates. Without a trusted confirmation resolver,
sensitive steps stay blocked. The user's task text is quoted into the prompt as data.

## Private desktop agent clock

In the private desktop agent composer, submit `/plan current time in UTC` to
an active agent with an existing `time_now` grant. The same default-off
`innovations.typed_plans` setting applies. The one-step template uses the
existing plan compiler and executor without a model call. The agent must have
workspace access, time remaining and a tool call available. The same visit,
live policy and pinned clock registration are checked before the read, and
the current run records its step and outcome. A successful reading names the
timezone. Unsupported plan commands and denied clock reads report the limit
without falling through to a model. Regular clock questions retain their
existing behavior. The read is recorded with agent run history.

## Purpose

A model proposes a complete multi-step plan once, as strict JSON. Rex validates it,
binds every step to canonical tool metadata and runs it through the existing
`ActionGraphExecutor` and tool lifecycle. Results are reported deterministically, so a
correctly planned five-step task needs one planning inference instead of one model
decision per dependent tool call plus a final reply.

Modules: `rex/actions/typed_plan.py` (compiler and runner) and
`rex/actions/graph_executor.py` (node preparation, branch skips, plan deadline).

## Document format `rex.typed_plan/1`

```json
{
  "schema": "rex.typed_plan/1",
  "objective": "File the inbox into the archive",
  "deadline_seconds": 120,
  "steps": [
    {"id": "survey", "tool": "fs_list", "args": {"path": "inbox"}},
    {"id": "archive", "tool": "fs_make_dir", "args": {"path": "archive"}},
    {
      "id": "move_report",
      "tool": "fs_move",
      "after": ["archive"],
      "requires": [{"ref": "survey.output.entries", "op": "contains", "value": "report.txt"}],
      "args": {"source": "inbox/report.txt", "destination": "archive/report.txt"}
    }
  ]
}
```

Step fields: `id`, `tool`, optional `args`, `after`, `when`, `requires`, `effect`,
`resources` and `verify`. Unknown fields anywhere are refused.

- `{"$ref": "<step>.output.<key or index>..."}` is the only special argument form. It
  is resolved at dispatch from a dependency's recorded output. The referenced step
  becomes a dependency automatically.
- `when` conditions select a branch. If one is false the step is skipped. Dependants
  of a skipped step still run, but any reference to its output is unavailable.
- `requires` conditions are preconditions. If one is false the step is blocked, its
  dependants are blocked, and the graph cannot remove or rewrite that condition
  during recovery. Use `requires` for safety gates.
- Condition operators: `equals`, `not_equals`, `in`, `contains`, `exists`, `absent`.
- `effect` may restate the canonical operation but cannot change it. Mutations always
  require independent verification; `verify` is accepted on mutations and refused on
  reads, because the tool lifecycle has no independent verifier for reads. `resources`
  only lets independent reads run in parallel; mutations always serialize.

## Trust boundary

The plan document is untrusted model output. Trusted Python callers supply the plan ID,
the dispatcher, the canonical tool metadata resolver, identity context and the
confirmation resolver.

- Only tools resolved by `tool_specs_from_registry` are plannable. Disabled,
  prohibited and `mcp:` tools are refused at compile time. Unconfigured tools are
  refused at compile time when the resolver is given the runtime config, and the
  dispatcher refuses them at run time in every case.
- Operation, confirmation and verification requirements come from canonical metadata.
  Sensitive tools need the executor's trusted confirmation resolver; a plan has no
  field that can confirm anything, and a caller's ambient `confirmed` value is replaced
  by the resolver decision. The resolver receives the node with the exact resolved
  arguments that will be dispatched, so an approval can be bound to them, including
  values taken from an earlier step's output.
- Top-level argument names beginning with `_` and the names `context`, `confirmed`,
  `user`, `user_id`, `request_id`, `plan_id` and `task_id` are refused. The tool
  lifecycle fills these handler keywords with `setdefault`, so plan-supplied values
  would otherwise reach handlers.
- Arguments and referenced outputs are bounded JSON values (string size, depth,
  collection length, finite numbers, 64-bit integers) with one total size budget per
  step shared by every reference it resolves, so repeated references cannot amplify a
  large output. Tool output that contains `$` keys or exceeds the bounds blocks the
  consuming step, so output cannot inject references.
- Nothing in a plan is evaluated or executed as code.

## Truthful outcomes

Each step ends `verified`, `completed` (reads), `attempted_unverified`, `failed`,
`cancelled`, `blocked` or `skipped`. `blocked` means the tool was never reached. A
mutation whose handler ran without a final outcome, for example one that ran and then
asked for confirmation, is `attempted_unverified`. The plan outcome is `attempted_unverified` if any
step may have written without independent verification, then `cancelled`, then
`failed` if any executed step did not succeed, otherwise `completed`. Verified progress
before a failure is retained and reported.

## Durable plan journal

`rex/actions/plan_journal.py` records an owner's plans in SQLite at
`default_journal_path(owner)`, inside that owner's private data folder. Pass the
`PlanJournal` to `run_typed_plan`; `resume_typed_plan(plan_id, ...)` continues after a
restart with no model call.

- The validated plan document and a fingerprint of the compiled plan are stored once.
  Resume recompiles the document under current tool metadata and refuses if it no
  longer compiles or no longer matches the fingerprint, including operation,
  verification, confirmation, and conflict keys. Another owner's plan ID or a
  different plan under the same ID is refused. Version 1 and 2 rows are retained
  for inspection but cannot resume because they predate current recovery rules.
- Each step is claimed in a committed transaction before its tool is called and
  settled with its canonical outcome afterwards. A verified result must carry the
  same action and plan correlation the graph requires, including on resume.
- A completed read runs again under current authorization. Its fresh output
  must match the recorded fingerprint on ordinary resume. An explicit recovery
  caller with exact approvals can use a different bounded, fingerprintable
  result to re-evaluate the same saved graph once under the same step and time
  limits. Original fingerprints and mutation receipts stay unchanged. A denied
  read, mismatched read arguments or unavailable fingerprint blocks dependents.
  A previously verified write or an unresolved attempt remains visible even if
  an earlier read now blocks that step.
- A verified mutation replays its recorded status without dispatch. Its
  previous output is unavailable to new steps. Use a separate authorized read
  to supply data a resumed plan needs. When recovery finds the exact journal
  receipt before requesting confirmation, it uses the receipt without a prompt.
- A mutation that was claimed but never settled, or whose handler ran without a
  verified result, is reported `attempted_unverified` and never retried automatically.
  An exception after claim reports that uncertainty in the current run as well.
  A mutation stopped before its handler ran (denied, needed confirmation) may be
  attempted again under current policy and approval.
- Reads that did not succeed may run again on resume.
- A replayed step whose resolved arguments differ from the recorded digest fails.
- The current journal stores private plan documents and fingerprints of completed
  serializable reads up to 256 KiB. It does not save raw tool output. The private
  `forget(plan_id)` method deletes one plan and its step records; broader retention
  rules are open.

## Exact single-use step approvals

`rex.actions.plan_approvals.PlanApprovalLedger` is an owner-private SQLite ledger at
`user_data_path(<owner>, "plans", "approvals.sqlite3")`, checked against redirection.
When `run_typed_plan` or `resume_typed_plan` receives the owner's ledger and one
trusted `approval_resolver` (a plain `confirmation_resolver` is then refused), all
mutations and any other step requiring confirmation work as follows:

1. The resolver receives a read-only `PlanActionReview`: plan and step IDs, tool,
   operation and a copy of the exact resolved arguments.
2. It returns an approval the owner's trusted review surface issued for that exact
   `PlanApprovalBinding`: owner, plan, action ID, tool, SHA-256 of the canonical
   arguments and SHA-256 of the reviewed registration's static capability metadata.
   When trusted policy supplies a success contract, the approval also binds its
   SHA-256 digest. The model document cannot supply a success contract.
   Only the owner can issue it, its lifetime is at most 10 minutes (default 5), and
   only a hash of the opaque ID is stored.
3. Review checks the approval. Dispatch recomputes the binding from the arguments
   being sent and the current registration, and the canonical tool lifecycle consumes
   the approval with one atomic update immediately before the handler runs
   (`effect_admission`). A refusal there is a denial with no effect, so the journal
   lets that step be approved and attempted again later.

A different argument, step, plan, owner or registration, an expired, revoked or
already consumed approval, or a non-canonical dispatcher dispatches nothing. Replayed
journal receipts need no new approval because they cause no new effect. Ledger rows
hold identifiers and digests only.

`owner_review_resolver(ledger, owner_user_id=..., confirm=..., is_current=...)` builds
the resolver for a trusted owner surface. It shows `plan_review_preview(review)`, a JSON
preview of the step, tool, operation, exact arguments and any success contract.
The preview must match the binding digests and fit the 2,048-character resident
channel preview limit. It issues an approval
only for the owner's own step, only after `confirm` returns exactly `True`, and only
while `is_current` holds before and after the prompt. Any other answer or error
issues nothing. For a step that requires review, the authenticated resident
channel carries the exact serialized preview to the Electron main process. It
shows the complete preview in a native dialog with cancellation selected by
default. Chat can start or cancel the request. Only the native confirmation can
send the decision. The bridge closes when its originating visit ends and Core
rechecks the owner selection before issuing an approval.

The ledger is not a sandbox: same-process code could call `issue`, so untrusted
plugins, generated skills and model output must stay outside Core (FCT-01 threat
model). Synthetic tests exercise volume argument validation, current permission,
confirmation, journaling and matching or missing readback. The intended Windows
audio output and the installed confirmation dialog still need physical acceptance.

## Idempotency limits

Every step is dispatched as action and request ID `<plan_id>:<step_id>`. The tool
lifecycle deduplicates mutations by owner, tool, request ID and argument digest within
one Core process. Re-running the same compiled plan replays a recorded write result.
A re-run whose resolved arguments changed is refused rather than repeated. That cache
does not survive a restart; the plan journal above does. Neither makes an external
provider idempotent: an interrupted write stays unverified until an authorized check.

## Evidence and remaining work

`tests/test_perf02_typed_plans.py` runs a five-step file organization through the real
registry, dispatcher and lifecycle in a temporary folder, with scripted deterministic
models. It records 1 model call for the typed plan and 6 for the matched iterative
baseline, with the same final file state. This is deterministic_mock evidence only.

`tests/test_perf02_plan_approvals.py` covers exact approvals: execution and
consumption, forged or mismatched bindings, owner checks, expiry and reuse at the
effect boundary, registration replacement, per-step approvals, resume after a restart
and durable revocation.

Open: installed review, audio and plan-history acceptance, broader Agent Runtime
plan support, installed changed-reading recovery, compensation for supported
tools, and matched measurements with local models on the designated hardware.
