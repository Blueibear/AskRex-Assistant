# Voice Pipeline Structured Log Contract

## Local flight recorder pilot

Set `innovations.flight_recorder` to `true` in the local Rex configuration
before restarting the process that runs the assistant. The default is off.
The recorder keeps up to 32 finished traces and 16 open traces, with at most
64 events per trace. Trace retention is 15 minutes from the start. Disabling
the recorder retires the in-process buffer. A restart also clears the buffer.

A trusted operator or developer can inspect the recorder in the same process
with `current_flight_recorder()` from `rex.runtime.flight_recorder`. Call
`last_failure()` and pass the returned trace to `explain_trace()` for
the last observed stage and a diagnostic follow-up. `export()` returns the
process-wide, redacted snapshot for internal inspection. The timeline uses
ephemeral IDs and a fixed vocabulary. It contains no conversation text, user
or session identifiers, or provider payloads.

Trusted in-process callers can build a scoped preview with
`preview_for_owner()` using the current authenticated owner from their own
authority boundary. The preview contains only that owner's finished Electron
and paired mobile turns with explicit identity. Shared microphone traces and
turns with fallback identity remain out of the preview. The recorder uses a
keyed, process-only tag to filter the buffer. Preview data contains no tag
and creates no file. With `explain=True` each previewed trace also carries the
`explain_trace()` result for that trace: the observed stage, fixed fact
sentences, the next evidence to check, and whether the timeline is complete.

The resident desktop Core answers the protected `desktop_flight_preview`
channel with the current owner's latest explained trace only. Settings >
System & Advanced > Turn diagnostics shows it. The Electron main process
accepts only the documented shape and keeps the previewed trace in memory for
that window visit. A timer discards the trace after 10 minutes; a later save
attempt then reports that the preview is too old. Leaving or hiding the window,
navigating, or showing another preview discards it sooner. Focus loss caused
by the save dialogs is deferred; if focus has not returned 750 ms after the
whole export finishes (including the write), the visit ends. A confirmed save
message stays visible after that. Saving requires a native review dialog and then a
save dialog. The file is rebuilt from the validated fields, written beside the
chosen path, renamed into place, and read back before Settings reports it as
saved. If the chosen file itself is a link, a folder or another non-file, it is
refused. The file omits the trace ID and all identity values.

Electron refuses a preview with more than 64 events, more than 48 facts, more
than 4 next-evidence sentences, or any sentence over 320 characters. Core
merges repeated fact sentences, so its fixed vocabulary stays well under those
bounds. `tests/fixtures/flight_preview_vectors.json` holds real Core previews,
including a truncated tool-heavy turn, that both the Python and Electron tests
check.

The recorder also observes each warm local engine lease (speech-to-text, voice
output and model engines managed by `rex.runtime.warm`) as a `resource` event
named `warm_lease`. It keeps only the admission class (`resident`, `loaded`,
`transient` when the memory budget was full, `degraded` whenever the fallback
is in use, including a cached fallback, or `failed` when the engine could not
be made ready), whether the use waited for another current use of the same
engine, and the time until the lease was granted. Waiting for another thread
to finish loading is included in the time but not marked as a wait. Repeated
consecutive uneventful reuse of an already loaded engine, such as voice output
taking a lease per chunk, is recorded once. Engine and model names are not
recorded. A failed admission is reported as the observed stage. These are
in-process observations only; they are not GPU, VRAM or free-memory readings.

The CLI and the mobile gateway do not expose this pilot. Captured failures
identify the stage that was reached. The cause still requires evidence from
that stage.

AskRex emits a stable set of structured timing records for each successful voice interaction. These records are additive to the existing human-readable voice logs and `VoiceLatencyTracker` summary; operators can use the canonical event names below without scraping log messages.

## Record fields

Every canonical voice-pipeline record includes:

- `event` ? one of the canonical event names below.
- `session_id` ? the process-scoped AskRex logging session identifier. It is stable for the lifetime of the running process.
- `interaction_id` ? the monotonically increasing voice interaction number within the `VoiceLoop` instance.
- `start_ns` ? an integer timestamp from `time.monotonic_ns()`. It is for elapsed-time calculations only and is not a wall-clock timestamp.
- `duration_ms` ? present on completed/ended stages where an elapsed interval is meaningful. It is a floating-point number of milliseconds.

When JSON logging is enabled, these fields appear under the record's `extra` object.

## Canonical events

| Event | Meaning | `duration_ms` |
|---|---|---|
| `wake_detected` | An activation was accepted and an interaction began. The historical event name is retained for compatibility; in default Hold-to-Talk mode this means manual activation, not wake-word detection. | No |
| `capture_started` | Command-audio capture started. | No |
| `capture_ended` | Command-audio capture returned. | Yes, capture interval |
| `stt_started` | The captured audio was handed to STT. | No |
| `stt_completed` | STT returned successfully. | Yes, STT interval |
| `llm_started` | Assistant response generation started. | No |
| `llm_completed` | Assistant response generation completed. | Yes, LLM interval; on the streaming path the scope overlaps TTS/playback and is labeled `timing_scope=streaming_llm_tts_playback` |
| `tts_started` | Spoken-response synthesis/playback handling began. | No |
| `playback_completed` | The configured speak/streaming-speak operation returned successfully, meaning AskRex finished the response-audio operation it can directly observe. | Yes, TTS/playback operation interval |

## Streaming overlap

The streaming path deliberately overlaps LLM token generation, sentence buffering, TTS, and playback. For that path `tts_started` may occur before `llm_completed`, and the `llm_completed` and `playback_completed` records carry `timing_scope=streaming_llm_tts_playback`. Those durations therefore describe the observable combined streaming interval rather than pretending the overlapping components were isolated.

## Voice Timer Corrections

Set `innovations.voice_corrections` to `true` to try duration review in the
local voice loop. The default is `false`. The selected desktop owner needs an
enrolled voice identity. The pilot supports a timer with one whole duration up
to 24 hours, such as "set a fifty-minute timer." A timer may also have a name of
one to three plain words, such as "set a pasta timer for ten minutes." Names
cannot contain numbers or duration words.

Say "call it sauce", or "No, sauce, not pasta", to change the draft's name.
Each answer may change only one detail. A named timer is created only when none
of the owner's running or paused timers already uses that name, ignoring case.
Rex checks this when the timer is created, so another owner's timers never block
the name. If the name is in use, no timer is created and the existing timer is
unchanged. Say the full command again with a different name.

Changes to one existing named timer are reviewed the same way: "pause the pasta
timer", "resume", "cancel" or "stop", and "add five minutes to the pasta timer"
or "remove 30 seconds from" it. Say "No, sauce, not pasta" to change the target,
citing the current name. For an adjustment, "No, ten, not five" changes the
amount. Saying "cancel" during review discards the request and changes no timer.
Rex checks the target only when the confirmed request runs: a name that matches
none or more than one of the owner's timers changes nothing. Requests without a
timer name, such as "cancel the timer", keep the ordinary voice path.

Rex reads back the draft. Say "No, fifteen, not fifty" to correct its duration,
then say "confirm" after hearing the change. A bare replacement amount uses the
unit of the cited old amount. For example, "No, fifteen, not 3000 seconds"
changes a 50-minute draft to 15 seconds. A fresh recording must match the
same selected owner at each step. Say "cancel" to discard the draft. The review
ends on an unrelated response, an owner change, or after 30 seconds. Once
submitted, changes require a new timer action.

The review requires full playback on the local audio path. A text-only fallback
or shortened playback cannot open confirmation.

## Failure behavior

A completion event is emitted only when that stage completes successfully. Existing `pipeline_timeout`, `stt_error`, `tts_error`, and other stage-specific error records remain the failure contract. AskRex must not emit a successful completion record for a timed-out or failed stage.


## Synthetic CI latency budgets

`tests/test_voice_latency_budget.py` exercises the real canonical `VoiceLoop` with synthetic,
non-hardware callbacks. The budgets below are regression guards for AskRex orchestration and
stage hand-offs; they are not end-user hardware, network, or model-provider SLAs. Real Whisper,
LLM, TTS, audio-driver, and speaker latency is tracked separately by runtime telemetry and the
[performance baseline](performance.md).

The first release uses intentionally wide margins so shared CI runners do not create false
failures while still catching accidental blocking calls, sleeps, or serial regressions.

| Synthetic stage | Budget key | Maximum |
|---|---|---|
| Activation accepted -> capture start | `activation_to_capture` | 250 ms |
| Capture callback | `capture` | 500 ms |
| STT callback | `stt` | 500 ms |
| LLM response callback | `llm` | 500 ms |
| TTS/playback callback | `tts_playback` | 500 ms |
| Activation -> playback complete | `total` | 2000 ms |

The budget test runs in the default pytest marker set because it uses synthetic callbacks and
completes in well under one second. If a budget is intentionally changed, update this table and
the enforced constants in the same change so documentation and CI cannot drift apart.

## Wake-word reliability evidence

US-046 adds a tracked synthesized acoustic fixture and report at `docs/voice/wakeword-report.md`. The built-in openWakeWord path is evaluated at the configured `0.50` activation threshold, with a `0.90` precision and `0.90` recall promotion threshold. The controlled fixture currently measures precision `0.800` and recall `1.000`, so wake-word remains beta. The fixture is a regression baseline, not a substitute for broader microphone, room-noise, distance, accent, and continuous-negative-audio deployment testing.

Longer Rex microphone windows are split into openWakeWord's native 1,280-sample (80 ms at 16 kHz) streaming chunks before peak aggregation so a wake phrase is not lost merely because its high-confidence frame occurs before the end of a one-second capture window.
