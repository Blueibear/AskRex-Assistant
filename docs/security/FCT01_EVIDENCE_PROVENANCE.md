# FCT-01 evidence provenance: threat model and trust boundary

Status: implemented in the copied continuation workspace on branch
`feat/fct01-provenance-repair` (base `a99fdf95`). Automated evidence only;
no live provider or device verification.

## Problem

The checkpoint marked a `SourceEvidence` object as canonical by storing its
`id()` in a module-level dictionary in `rex/tools/dispatcher.py`. Any code
that could import that module could add a fabricated source to the
dictionary, and the dictionary grew for the lifetime of the process. Moving
such a registrar to another "private" name, a frozen dataclass, a closure, or
a function default does not change the result: Python object opacity is not
a security boundary.

## Trusted computing base

First-party Rex Core code running in the Core process, including the
first-party provider adapters (`plugins/web_search`, the OpenWeatherMap
weather tool, and the injected owner-authorized private reader), is trusted.
Code with that level of access can always read or rewrite process memory, so
no in-process data structure can defend against it.

Untrusted executable code (OpenClaw/ClawHub tools, MCP servers, generated or
Forge candidate skills) must run behind a process boundary. Across that
boundary it can only return data, and data is handled below.

## Untrusted inputs this boundary defends against

| Input | Example forgery | Control |
|---|---|---|
| Language-model output | Invented URL, title, publisher, or citation ID | Citations render only from ledger entries; model text never creates a source |
| Tool or plugin return value | A handler returns a `WebSearchRetrievalRecord` or `SourceEvidence` it built | Receipts are issued only for the exact canonical handler objects and their structured provider records |
| Same-name tool | A different `weather_now` or `private_document_search` handler | Handler identity, not tool name, gates receipt issue |
| Formatted strings | "Title - https://..." parsed after success | Strings and arbitrary mappings never produce receipts |
| Producer-built `SourceEvidence` | Real source ID with altered title/publisher/locator/trust | Validation compares against the admitted entry and rejects any metadata mismatch |
| Receipt look-alike | An object with the same fields | Projection requires the exact outstanding receipt object of the issuing dispatcher |
| Receipt replay | Reusing a receipt in a later turn | Receipts are single use and consumed on projection |
| Cross-user reuse | James's retrieval supporting Cole's reply | Receipts and ledgers are bound to the requester; mismatches fail closed |
| Cross-turn reuse | Evidence admitted in turn 1 cited in turn 2 | Each turn creates its own ledger; other ledgers resolve nothing |
| Private evidence leakage | Another user's document cited | Private records require the owner as requester at issue, admission, and validation |
| Stale facts | Two-hour-old weather presented as current | Trusted dispatcher clock and a one-hour current-claim bound |
| Unsupported claims | Topic-related excerpt, negation, reversal, condition, different number | Deterministic bounded excerpt support check (existing) |
| Resource exhaustion | Unprojected receipts or runaway admission | 256 outstanding receipts per dispatcher; 32 sources per ledger |

## Design

1. `ToolDispatcher.dispatch()` runs the canonical lifecycle. For the exact
   canonical handlers it issues a frozen `_CanonicalRetrievalReceipt` carrying
   the structured provider record, request ID, trusted retrieval time, and the
   requester user ID from the execution context. Outstanding receipts are
   held per dispatcher instance in a bounded ordered map. There is no
   module-level or class-level store.
2. `ActionDispatcher` creates one `EvidenceLedger` per factual turn, bound to
   the validated effective user, and passes it to
   `ToolDispatcher.source_from_retrieval_receipt(receipt, requester_user_id=..., ledger=...)`.
3. Projection verifies that the receipt is the issuing dispatcher's
   outstanding object, that both the ledger and the receipt belong to the
   requester, consumes the receipt, builds `SourceEvidence` from the provider
   record, and admits it to the ledger.
4. `ResponseEvidence(sources, claims, ledger)` validates each substantial
   claim against `ledger.resolve(source_id)`. A missing ledger, an
   unregistered ID, a ledger for another requester, or a supplied source
   whose metadata differs from the admitted entry is rejected. Citation
   metadata always comes from the admitted entry.
5. The mobile terminal projection (`terminal_evidence`) and the accepted v1
   wire shape are unchanged.

## Final delivered response (follow-up review F1, F2, F4)

The evidence gate in `ResponseBuilder` applies to the complete delivered
body, not to one producer's part of it:

- Every sentence of a model-generated reply, including plugin output appended
  under "Additional info:", must be backed by a validated ledger claim or be
  on the narrow non-assertive allow-list in `rex/response/conversational.py`.
  The display label is skipped; the lines under it are validated like any
  other sentence. Plugins have no evidence contract, so a plugin fact makes
  the whole reply abstain.
- The allow-list never trusts question syntax. Clarification questions match
  fixed templates whose only open slots are a closed noun list and pronouns;
  offers use a fixed verb set with a short object that carries no numbers,
  names, premises, or embedded claims. Premise introductions ("did you
  know"), spelled-out numbers, reported claims ("I'd say"), and "that"
  clauses are rejected.
- Tool output never grounds model prose. For first-party `time_now` results,
  `route_if_tool_request` records a typed `TextToolObservation` and the
  dispatcher delivers a Rex-rendered sentence built from the validated
  `local_time`, `date`, and `timezone` fields (`rex/response/canonical_time.py`).
  The model paraphrase and any plugin text are discarded for that turn. An
  inconsistent result renders nothing and the model text is gated normally.
- A canonical control message counts as Rex-authored only when first-party
  code recorded the substitution during the turn
  (`rex.tools.result_handler.record_control_replacements`). A model that emits
  the same words is still validated.

## Guards

- `tests/test_fct01_evidence.py` walks module globals, class attributes,
  function defaults, keyword defaults, and closures of the evidence,
  dispatcher, action, and response modules and fails if any ledger, receipt,
  admitted source, or bound admission method is reachable.
- A repository guard fails if any `rex` module other than
  `rex/tools/dispatcher.py` calls the ledger admission method. This prevents
  accidental first-party misuse; it is a governance check, not isolation.

## Residual risks

- First-party code in the Core process can still forge evidence deliberately.
  That is inherent to a single-process design; keep untrusted code out of
  process.
- The support check is lexical and conservative. It is not general
  entailment; paraphrases fail closed.
- Duplicate sources from one origin are not yet scored for independence;
  the v1 response contract binds one response to one claim.
