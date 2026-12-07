# One-sentence voice corrections (innovation C7)

Flag: `innovations.voice_corrections` (default off). Rollback: turn the flag off;
voice turns then use the ordinary path with no review.

## What it does

In the local voice loop, a recognized timer request becomes a short-lived,
owner-bound pending interpretation before anything is dispatched:

- A new timer: one whole duration up to 24 hours and an optional name of one to
  three plain words.
- A change to one named timer: pause, resume, cancel or stop, or add or remove a
  single amount.

Rex reads the draft back aloud and waits for "confirm", "cancel" or one
correction. Each answer can change one slot only: the duration ("No, fifteen,
not fifty"), the new timer's name ("call it sauce", "No, sauce, not pasta"), the
target of a change ("No, sauce, not pasta") or the adjustment amount. After a
change, Rex reads the new draft back and asks for a fresh confirmation. Anything
else ends the review and asks for the full command.

If a supported unnamed pause, resume or cancel request matches two to four
distinctly named timers, Rex asks which one. The selected owner can answer with
a short phrase such as "the tea one". Rex reads back that action and waits for
a separate confirmation. The same owner must speak the command, the choice,
and the confirmation. The confirmed turn uses the record ID from the original
list, so a replacement with the same name cannot receive the action. This
short reply is supported when VoiceLoop and Assistant share a process.
The resident Voice Agent's socket adapter still needs a reviewed contract
for that continuation.

The review never grants authority. The confirmed request enters the ordinary
TurnEngine, permission, lifecycle and verification path as canonical command
text that must parse back to the exact reviewed action. The canonical timer tool
resolves the target for the validated owner, refuses none or several matches,
and refuses a timer or alarm name that the owner's current timers or alarms
already use.

## Boundaries

- The selected desktop owner must have an enrolled voice. Every recording in the
  review must be recognized as that owner, and the selection must not change.
- The draft expires after 30 seconds, on cancellation, owner change or an
  unrelated answer.
- Readback requires full local audio playback. Text-only or shortened playback
  cannot open confirmation.
- The voice loop receives choices from the canonical timer tool. Offered IDs
  stay inside the local interaction. The tool rechecks the owner, name and
  eligible timer state before dispatch.
- A correction spoken after dispatch is a new request. It never rewrites or
  undoes the dispatched action.
- An unnamed request with one match goes through normal dispatch. If offered
  matches cannot be named distinctly, Rex speaks the ordinary question.

## Acceptance map (automated, synthetic)

All tests are in `tests/timekeeping/test_voice_timer_review.py` and
`tests/timekeeping/test_tools.py`. They use synthetic owners, timers and audio
frames; they are `local_automated` evidence only.

| Scenario | Coverage |
|---|---|
| Amount change | `test_correction_changes_only_the_current_duration`, `test_voice_timer_review_before_canonical_admission` |
| Timer name and target | `test_named_timer_review_submits_the_corrected_name`, `test_reviewed_timer_action_dispatches_only_the_confirmed_owner_target` |
| Similar names | `test_c7_acceptance_dispatched_and_similar_names[similar]` |
| Double correction | `test_voice_timer_review_before_canonical_admission` (two duration changes), `test_named_timer_review_submits_the_corrected_name` (name then duration) |
| Ambiguous reference | "No, change that one" in `test_reviewed_timer_uses_canonical_dispatch_and_preserves_existing_timer`. Legacy duplicates in `test_reviewed_timer_action_dispatches_only_the_confirmed_owner_target`. Confirmed choice, different speaker, cancellation and replaced timer in `tests/speech/test_simulated_voice_turn.py`. |
| Cancelled turn | `test_voice_timer_review_before_canonical_admission[...cancelled]` |
| Expired draft | `test_voice_timer_review_before_canonical_admission[...expired]` |
| Different speaker or owner | the `bob` speaker and `owner_reselected` cases in `test_voice_timer_review_before_canonical_admission` |
| Already dispatched | `test_c7_acceptance_dispatched_and_similar_names[dispatched]` |
| Cross-user names and targets | `test_reviewed_named_timer_requires_an_unused_name_at_admission`, `test_manage_tool_refuses_a_name_the_owner_is_already_using`, `test_manage_tool_refuses_an_alarm_name_the_owner_is_already_using` |

## Not yet proven

Real microphone recognition, speaker-recognition accuracy, audible readback on
the installed Windows candidate, and turn latency with the review enabled. These
need the designated tester on real hardware; see the C7 entries in
`Continuation-Reports/REMAINING-GATES.md`.
