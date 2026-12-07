# Two-depth answers (innovation C8)

Status: local implementation with deterministic tests. Default off.

When `innovations.two_depth_answers` is exactly `true`, a non-streaming spoken
reply (`Assistant.generate_reply(..., voice_mode=True)`) may be spoken as a
short summary followed by "Say tell me more for the rest."

## Rules

- The summary is a verbatim prefix of whole sentences from the same verified
  final text that ResponseBuilder produced. No second model call is made.
- If any omitted sentence carries a qualification, such as a negation,
  exception, warning, uncertainty, estimate or failure, or asks a question, the
  whole answer is spoken instead. A question is never held back behind "tell me
  more".
- Intent shortcut, cached and model replies use the same rule. Each is the full
  text that history recorded and delivery released.
- A single long sentence, or text that cannot be split safely, is spoken whole.
- History records the full answer, not the summary.
- The omitted text is held in memory only, for one validated owner and one
  trusted turn origin (source and paired device), for 120 seconds and one use.
- Any new turn by that owner and origin retires the held text. Only an
  immediate "tell me more" receives it, inside the ordinary TurnEngine turn.
  Another owner or device finds nothing and gets the ordinary pipeline.
- Model-failure replies, screen replies and streamed delivery are unchanged.

## Limits

Desktop and phone screens do not yet show the full text beside a spoken summary. Spoken duration has not
been measured on real audio hardware, and the qualification check is a
conservative word list, not semantic understanding.
