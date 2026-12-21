# Local voice streaming

This optional desktop profile streams XTTS v2 audio from a verified reply to
one selected local speaker. It uses 10 audio tokens per chunk and a 30 ms
pre-roll. Smart speakers keep their existing route. Tool approvals, identity
checks and response verification still apply.

## Set up an isolated Windows trial

1. Use a separate QA runtime and test user with cloud access, live integrations,
   file logging, transcript storage and conversation export disabled. Record
   the candidate commit and back up the QA configuration. Leave the installed
   app and its managed CPU runtime alone.
2. In the external voice environment, verify Whisper, the selected wake model,
   Coqui XTTS and the audio driver. Provision licensed XTTS v2 weights and
   bundled voices before testing. An incomplete cache stops streaming. Keep
   restricted checkpoint loading enabled.
3. Start an authenticated loopback server for GPT-OSS 20B. Verify the model ID
   and endpoint. On two GPUs, select the text GPU in the server and expose the
   speech GPU to the voice process with `CUDA_VISIBLE_DEVICES` before launch.
   Confirm the card names in each process. The profile does not assign GPUs.
4. Merge these values into the QA `config/rex_config.json`, adjusting the port
   and speaker name to match the local installation. Keep credentials out of
   the file. The STT device setting controls Whisper only. For a CPU-only
   speech trial, also hide CUDA devices from the voice process.

```json
{
  "runtime": {
    "persist_history": false,
    "transcripts_enabled": false,
    "file_logging_enabled": false,
    "conversation_export": false
  },
  "response_cache": { "ttl": 0 },
  "models": {
    "voice_local_streaming": true,
    "llm_provider": "openai",
    "llm_model": "gpt-oss-20b",
    "llm_max_tokens": 512,
    "llm_temperature": 0.0,
    "stt_model": "base",
    "stt_device": "cuda",
    "tts_provider": "xtts",
    "tts_speed": 1.0,
    "tts_voice": "Aaron Dreschner"
  },
  "openai": {
    "base_url": "http://127.0.0.1:1234/v1",
    "model": "gpt-oss-20b"
  }
}
```

Select the current microphone and a local output that accepts 24 kHz mono
float audio. Recheck device indices after hardware changes. Leave
`audio.tts_output_device` unset. Restart the QA voice process. Only eligible
routine voice requests to a recognized local GPT-OSS endpoint request low
reasoning effort. Complex questions and tool calls keep their usual settings.

## Verify hands-free operation

With the tester present and consenting, confirm the active wake phrase and a
live detector attempt. Listen for false triggers during 30 seconds of quiet.
For English openWakeWord trials with the built-in Hey Jarvis model, select the
matching wake phrase in the QA profile. Whisper uses that spelling as a hint
unless a custom prompt is present. In that same English profile Whisper base
on CUDA uses a beam size of two. The microphone audio for speaker verification
is unchanged. The local XTTS stream defaults to 165 spoken characters for up
to two sentences, including in the desktop bridge. Set a positive integer
in `models.tts_max_spoken_chars` to override the default. For example, 120
restores the shorter threshold. This controls when Rex shortens a reply.
Short utterances and the desktop handoff can exceed very small thresholds.
The desktop displays the full sanitized answer before waiting for speech.
Voice transcript events log only role, character count and process ID.

Say the wake phrase and ask "What is seven
plus five?" Expect one clear answer of twelve on the selected speaker.
Reject extra syllables or an incorrect equation. Confirm capture,
transcription, a verified answer, `xtts_stream` playback and a new detector
attempt. Repeat five cycles without touching the controls.

Repeat with "Who made you?", "How are you?", "How much is nine plus six?",
"How many minutes are in two hours?" and "What is eight times three?".
Check that the introduction includes the second sentence. The duration
question must return 120 minutes without a model or tool call. Count a refusal
as unanswered even when it was clearly audible. Record retries separately.

Check stop and restart. With the QA output unavailable, expect a visible
failure without replay elsewhere. Record only stage outcomes, timings and
device metadata. First write time cannot confirm audible playback. Keep
packaged setup and background acceptance separate from this development trial.

## Roll back

Stop QA listening and confirm capture ends. Restore the saved QA settings
or set `models.voice_local_streaming` to `false` and restart the QA process.
Close the temporary server if it was started solely for this test.
