# Mistake lessons (innovation C2)

Status: local implementation with deterministic tests. Default off.

`rex.lessons` turns reviewed mistakes into data-only regression cases. It is
not a learning system and it never changes code, permissions, prompts or
privacy settings.

## Records

A mistake candidate holds one category, a capability label, a fixed input, the
wrong outcome that was observed and the corrected expected outcome. It also
holds the app version, its evidence class (`synthetic` or `owner_reported`),
its review status and whether the owner confirmed it is redacted.

Candidates live in `data/users/<owner>/lessons/candidates.json`. They are
separate from memory facts and from `rex.procedural_memory`. Every call takes a
validated owner. Another owner's candidate ID behaves exactly like an unknown
one. Writes are atomic under the shared cross-process file lock. An unreadable
store is reported and left untouched. Redirected storage paths are refused. Each
owner may keep at most 200 candidates.

## Supported categories

Each category is evaluated against an existing deterministic boundary:

| Category | Boundary | Expected outcome |
|---|---|---|
| `context_budget` | `rex.context.budget.conservative_token_count` | `min_tokens` |
| `user_id_validation` | `rex.identity.validate_user_id` | `accepted` |
| `action_transition` | `rex.actions.lifecycle.ActionLifecycle` | `allowed` |
| `legacy_status` | `rex.actions.lifecycle.lifecycle_from_legacy_status` | `state` |
| `intent_route` | `rex.intent.router.IntentRouter.route` | `intent_types` |

Inputs are strict JSON shapes with bounded strings and counts. Long text is
described as segments, such as a repeated space with a count, so a regression
for a large input stays small. Model output is never an evaluator.

## Review and rollback

Collection requires `innovations.mistake_lessons` to be exactly `true`.
Approval requires the owner to confirm redaction. Only approved, redacted
cases become regressions. Only `synthetic` cases are eligible for committed
repository fixtures; owner-reported cases stay in private storage.

Turning the flag off stops new candidates. Review and approved regressions keep
working.

The owner surface is the CLI, acting only on the resolved user's store:

- `rex lessons list` shows candidate metadata, never case inputs.
- `rex lessons add FILE` saves one candidate from a JSON object with
  `category`, `capability`, `input`, `observed`, `expected` and
  `evidence_class`. It needs the flag.
- `rex lessons review ID --approve --confirm-redacted` or `--reject`.
- `rex lessons run [--fixtures PATH]` runs approved cases, plus an optional
  synthetic case file, and exits 1 if any case fails.

## Evidence

`tests/fixtures/lessons/c2_synthetic_cases.json` holds five synthetic cases
for five distinct earlier defects: the whitespace prompt undercount, rewriting
invalid user IDs into valid ones, promoting an unverified action, counting a
generic success status as verified and sending live-news requests to
ungrounded generation. `tests/test_c2_mistake_lessons.py` runs each case
against current behavior, where it passes, and against a deliberate
reproduction of the old behavior, where it fails.

## Limits

These checks are local and deterministic. Failures that depend on speech
acoustics, live services or subjective judgment need a separate manual
acceptance scenario. There is no desktop or phone review surface yet, and
nothing records candidates automatically from conversation corrections.
