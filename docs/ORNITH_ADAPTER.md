# Experimental Ornith 1.5 adapter for local testing

Use synthetic inputs to evaluate Ornith 1.5 in LM Studio. Only code that
explicitly creates an `OrnithAdapter` uses it. The standard AskRex provider,
tool execution, agent routing, mobile permissions and default model stay unchanged.

## Requirements

Provision a trusted local LM Studio instance separately. Bind it to
`127.0.0.1:1234` and load the model with ID `ornith-1.5-9b`. The adapter uses
the existing Requests dependency to send OpenAI-compatible requests to
`http://127.0.0.1:1234/v1/chat/completions`. No model files are included.

The default request uses temperature 0.6, top-p 0.95, top-k 20, min-p 0,
repetition penalty 1, minimal reasoning and an output limit of 2,048 tokens.

## Available interface

- `generate(prompt)` returns plain text.
- `complete_json(messages, schema)` requests structured output and validates
  it locally against a limited JSON Schema subset.
- `propose_tool(messages, allowed)` checks a single proposed tool call against
  the supplied names and argument schemas.
- `propose_plan(goal, context, allowed)` supplies each allowed tool's argument
  schema and requests a JSON object containing a bounded `steps` array. The
  adapter validates the arguments before passing the steps to the existing
  AskRex `LLMPlanner` parser for review.

The caller defines the allowed tools and their effects. A proposal involving
a declared write sets `approval_required=True`. No proposal grants permission
or runs a tool, even when the declared effect is read-only.

## Example with a synthetic inventory

    from rex.integrations.ornith_adapter import OrnithAdapter, ToolContract

    inventory = ToolContract(
        name="list_devices",
        description="Read the sandbox device inventory",
        parameters={
            "type": "object",
            "properties": {"category": {"type": "string"}},
            "required": ["category"],
            "additionalProperties": False,
        },
        effect="read",
    )
    adapter = OrnithAdapter()
    result = adapter.propose_tool(
        [{"role": "user", "content": "List desk lamps"}],
        [inventory],
    )
    # Inspect result.ok, result.value, and result.approval_required.
    # Never dispatch result.value without external authorization.

## Safety and failure behavior

- The fixed HTTP client ignores proxy settings and ambient credentials,
  rejects redirects and never retries or falls back to another provider.
  Connection and read timeouts are 5 and 60 seconds respectively.
- Invalid or incomplete structured results, duplicate JSON keys, unknown
  tools and undeclared top-level arguments prevent a successful proposal.
- The model receives the messages, tool definitions and context you supply.
  Use only synthetic data. A loopback address cannot establish the server's
  identity or control how it processes requests.

## Verification

Run `python -m pytest tests/test_ornith_adapter.py tests/test_llm_planner.py`
from the repository root. These tests use synthetic responses. They do not
require a live model, microphone, speaker or device.

## Remaining production gates

Before production routing, add the owner/device authorization and approval
integration at the canonical dispatcher, voice hardware tests, real STT/TTS,
persistent state, failure/restart coverage, and independent review of this
branch. Preserve AskRex's existing model as the default until explicitly approved.
