"""Opt-in Ornith adapter validation. All LLM responses are synthetic."""

from __future__ import annotations

import inspect
import json

import pytest
import requests

from rex.integrations.ornith_adapter import (
    GuardedResult,
    InvalidProposal,
    OrnithAdapter,
    ToolContract,
    validate_value,
)

LAMPS = ToolContract(
    name="list_devices",
    description="Read the synthetic device catalog.",
    effect="read",
    parameters={
        "type": "object",
        "properties": {"category": {"type": "string", "enum": ["desk lamp"]}},
        "required": ["category"],
        "additionalProperties": False,
    },
)
WRITE = ToolContract(
    name="set_light",
    description="Set a mock light after authorization.",
    effect="write",
    parameters={
        "type": "object",
        "properties": {"device_id": {"type": "string"}, "on": {"type": "boolean"}},
        "required": ["device_id", "on"],
        "additionalProperties": False,
    },
)
SIMPLE = {
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}


def response(content=None, *, finish="stop", calls=None):
    message = {"content": content, "tool_calls": calls}
    return {"choices": [{"message": message, "finish_reason": finish}]}


def tool_call(name, arguments):
    return {"type": "function", "function": {"name": name, "arguments": arguments}}


class FakeClient:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[dict] = []
        self.urls: list[str] = []

    def send(self, request, **kwargs):
        self.urls.append(request.url)
        self.requests.append(json.loads(request.body))
        assert request.method == "POST"
        assert not kwargs["proxies"]
        assert kwargs["timeout"] == (5.0, 60.0)
        assert "Authorization" not in request.headers
        item = self.answers.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, requests.Response):
            return item
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(item).encode()
        return result


@pytest.fixture
def adapter(monkeypatch):
    def create(*answers):
        client = FakeClient(*answers)
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", client.send)
        return OrnithAdapter(), client

    return create


def test_adapter_only_allows_explicit_loopback():
    for url in (
        "https://api.openai.com/v1",
        "http://example.com/v1",
        "http://localhost:1234/v1",
        "http://127.0.0.1:1234/evil",
        "http://127.0.0.1:1234/v1?secret=1",
        "http://127.0.0.1:8080/v1",
        "http://@127.0.0.1:1234/v1",
        "http://127.0.0.1:1234/v1?",
        "http://127.0.0.1:1234/v1\n",
    ):
        with pytest.raises(ValueError):
            OrnithAdapter(base_url=url)
    OrnithAdapter(base_url="http://127.0.0.1:1234/v1")
    with pytest.raises(TypeError):
        inspect.signature(OrnithAdapter).bind(client=FakeClient())


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_no_redirects_or_ambient_proxy(adapter, monkeypatch, status):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:1234")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://remote.invalid/v1")
    redirect = requests.Response()
    redirect.status_code = status
    redirect.headers["Location"] = "http://remote.invalid/destination"
    redirect._content = b""
    subject, client = adapter(redirect, response('{"value":42}'))
    assert not subject.complete_json([{"role": "user", "content": "test"}], SIMPLE).ok
    assert client.urls == ["http://127.0.0.1:1234/v1/chat/completions"]


@pytest.mark.parametrize("choices", [[], [None], [{}, {}], [{"message": "bad"}]])
def test_malformed_transport_response_is_not_a_proposal(adapter, choices):
    subject, _ = adapter({"choices": choices})
    assert not subject.complete_json([{"role": "user", "content": "test"}], SIMPLE).ok


@pytest.mark.parametrize(
    "bad",
    [
        {"category": "desk lamp", "extra": True},
        {"category": 12},
        {"category": "device"},
        {},
    ],
)
def test_tool_schema_rejects_malformed_or_extra_args(bad):
    with pytest.raises(InvalidProposal):
        validate_value(LAMPS.parameters, bad)


def test_contract_rejects_permissive_or_unknown_schemas():
    with pytest.raises(ValueError):
        ToolContract("unsafe", "Unsafe", {"type": "object", "properties": {}})
    with pytest.raises(ValueError):
        ToolContract(
            "unsafe",
            "Unsafe",
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {"x": {"type": "null"}},
            },
        )


def test_schema_call_uses_sampler_and_server_schema(adapter):
    subject, client = adapter(response('{"value":42}'))
    result = subject.complete_json([{"role": "user", "content": "42"}], SIMPLE)
    assert result.ok and result.value == {"value": 42}
    data = client.requests[0]
    assert data["model"] == "ornith-1.5-9b"
    assert (data["temperature"], data["top_p"], data["max_tokens"]) == (0.6, 0.95, 2048)
    assert data["top_k"] == 20
    assert data["reasoning_effort"] == "minimal"
    assert data["response_format"]["type"] == "json_schema"
    assert data["response_format"]["json_schema"]["strict"] is True


@pytest.mark.parametrize(
    "reply,finish",
    [
        ("", "stop"),
        (chr(96) * 3 + 'json\n{"value":42}\n' + chr(96) * 3, "stop"),
        ('{"value":"42"}', "stop"),
        ('{"value":42,"extra":0}', "stop"),
        ('{"value":42}', "length"),
    ],
)
def test_invalid_structured_responses_fail_closed(adapter, reply, finish):
    subject, _ = adapter(response(reply, finish=finish))
    assert not subject.complete_json([{"role": "user", "content": "test"}], SIMPLE).ok


def test_schema_transport_failure_is_no_action(adapter):
    subject, _ = adapter(ConnectionError("test outage"))
    result = subject.complete_json([{"role": "user", "content": "test"}], SIMPLE)
    assert result == GuardedResult(False, reason="backend_unavailable")


def test_tool_proposals_are_never_executed_and_writes_require_approval(adapter):
    subject, client = adapter(
        response(
            None,
            finish="tool_calls",
            calls=[tool_call("set_light", '{"device_id":"mock-office-lamp-01","on":true}')],
        )
    )
    result = subject.propose_tool(
        [{"role": "user", "content": "turn on mock lamp"}], [LAMPS, WRITE]
    )
    assert result.ok and result.approval_required
    assert result.value == {
        "tool": "set_light",
        "args": {"device_id": "mock-office-lamp-01", "on": True},
    }
    assert client.requests[0]["tool_choice"] == "auto"


def test_read_only_proposal_does_not_need_write_approval(adapter):
    subject, _ = adapter(
        response(
            None, finish="tool_calls", calls=[tool_call("list_devices", '{"category":"desk lamp"}')]
        )
    )
    result = subject.propose_tool([{"role": "user", "content": "list"}], [LAMPS])
    assert result.ok and not result.approval_required


@pytest.mark.parametrize(
    "calls",
    [
        [tool_call("unknown", "{}")],
        [tool_call("set_light", '{"device_id":"mock-office-lamp-01","on":"true"}')],
        [tool_call("set_light", '{"device_id":"mock-office-lamp-01","on":true,"foo":1}')],
        [tool_call("set_light", "not json")],
        [
            tool_call("set_light", '{"device_id":"mock-office-lamp-01","on":true}'),
            tool_call("list_devices", '{"category":"desk lamp"}'),
        ],
    ],
)
def test_invalid_tool_call_is_blocked(adapter, calls):
    subject, _ = adapter(response(None, finish="tool_calls", calls=calls))
    assert not subject.propose_tool([{"role": "user", "content": "test"}], [LAMPS, WRITE]).ok


def plan_answer(*steps):
    return response(json.dumps({"steps": list(steps)}))


def test_plan_messages_match_wrapped_schema_and_include_tool_arguments(adapter):
    step = {"tool": "list_devices", "args": {"category": "desk lamp"}, "description": "List"}
    subject, client = adapter(plan_answer(step))
    goal = "Find the desk lamp"
    context = {"room": "mock office"}
    allowed = [LAMPS, WRITE]
    assert subject.propose_plan(goal, context, allowed, max_steps=2).ok

    (request,) = client.requests
    system, user = request["messages"]
    assert (system["role"], user["role"]) == ("system", "user")
    assert "JSON object" in system["content"]
    assert '"steps"' in system["content"]
    assert "1 to 2" in system["content"]
    assert "args_schema" in system["content"]
    assert "tools" not in request
    assert json.loads(user["content"]) == {
        "goal": goal,
        "context": context,
        "allowed_tools": [
            {"name": t.name, "description": t.description, "args_schema": t.parameters}
            for t in allowed
        ],
    }
    schema = request["response_format"]["json_schema"]["schema"]
    assert schema["type"] == "object" and schema["required"] == ["steps"]
    steps = schema["properties"]["steps"]
    assert steps["type"] == "array" and (steps["minItems"], steps["maxItems"]) == (1, 2)
    assert steps["items"]["properties"]["tool"]["enum"] == [t.name for t in allowed]


def test_plan_reuses_askrex_parser_and_stages_write_action(adapter):
    step = {
        "tool": "set_light",
        "args": {"device_id": "mock-office-lamp-01", "on": True},
        "description": "Propose switching on mock light",
    }
    subject, client = adapter(plan_answer(step))
    proposal = subject.propose_plan("Turn on the test light", {}, [WRITE, LAMPS])
    assert proposal.ok and proposal.approval_required
    assert len(proposal.value.steps) == 1
    assert proposal.value.steps[0].tool == "set_light"
    assert proposal.value.steps[0].args == step["args"]
    assert client.requests[0]["response_format"]["type"] == "json_schema"


def test_plan_read_only_requires_no_write_approval(adapter):
    step = {
        "tool": "list_devices",
        "args": {"category": "desk lamp"},
        "description": "Look up the lamp",
    }
    subject, _ = adapter(plan_answer(step))
    proposal = subject.propose_plan("Find a lamp", {}, [LAMPS])
    assert proposal.ok and not proposal.approval_required


@pytest.mark.parametrize(
    "step",
    [
        {"tool": "send_email", "args": {"recipient": "x"}, "description": "Unsafe"},
        {
            "tool": "set_light",
            "args": {"device_id": "mock-office-lamp-01", "on": "true"},
            "description": "Wrong boolean",
        },
        {
            "tool": "set_light",
            "args": {"device_id": "mock-office-lamp-01", "on": True, "extra": 1},
            "description": "Unexpected field",
        },
    ],
)
def test_plan_unknown_or_malformed_steps_are_not_executable(adapter, step):
    subject, _ = adapter(plan_answer(step))
    proposal = subject.propose_plan("test plan", {}, [WRITE])
    assert not proposal.ok and proposal.value is None


@pytest.mark.parametrize(
    "reply",
    [
        "{}",
        '[{"tool":"set_light","args":{"device_id":"mock","on":true},"description":"Set"}]',
        '{"steps":[]}',
        '{"steps":[{"tool":"set_light","args":{},"description":"bad"}]}',
    ],
)
def test_incomplete_plan_is_denied(adapter, reply):
    subject, _ = adapter(response(reply))
    proposal = subject.propose_plan("test plan", {}, [WRITE])
    assert not proposal.ok


def test_bounded_plan_size(adapter):
    step = {"tool": "list_devices", "args": {"category": "desk lamp"}, "description": "list"}
    subject, _ = adapter(plan_answer(*[step] * 5))
    proposal = subject.propose_plan("list", {}, [LAMPS], max_steps=4)
    assert not proposal.ok


def test_normal_chat_can_generate_without_tools(adapter):
    subject, client = adapter(response("Hello"))
    assert subject.generate(messages=[{"role": "user", "content": "Say hello"}]) == "Hello"
    assert "tools" not in client.requests[0]
    assert "response_format" not in client.requests[0]


@pytest.mark.parametrize("text,finish", [("", "stop"), ("No answer", "length")])
def test_chat_rejects_empty_or_truncated_answer(adapter, text, finish):
    subject, _ = adapter(response(text, finish=finish))
    with pytest.raises(InvalidProposal):
        subject.generate("Hello")


def test_tool_contract_rejects_unapproved_schema_types():
    with pytest.raises(ValueError):
        ToolContract(
            name="unsupported",
            description="Oops",
            parameters={
                "type": "object",
                "properties": {"x": {"type": "string", "pattern": "^x$"}},
                "additionalProperties": False,
            },
        )


def test_duplicate_tools_disallowed_before_any_model_request(adapter):
    subject, client = adapter()
    with pytest.raises(ValueError):
        subject.propose_tool([{"role": "user", "content": "x"}], [LAMPS, LAMPS])
    assert not client.requests


def test_endpoint_fragment_is_rejected():
    with pytest.raises(ValueError):
        OrnithAdapter(base_url="http://127.0.0.1:1234/v1#injected")


@pytest.mark.parametrize(
    "bad_json",
    [
        '{"value":42,"value":43}',
        '{"value":NaN}',
        '{"value":Infinity}',
    ],
)
def test_nonstandard_json_is_rejected(adapter, bad_json):
    subject, _ = adapter(response(bad_json))
    result = subject.complete_json([{"role": "user", "content": "test"}], SIMPLE)
    assert not result.ok


def test_duplicate_tool_argument_keys_are_rejected(adapter):
    subject, _ = adapter(
        response(
            None,
            finish="tool_calls",
            calls=[
                tool_call("set_light", '{"device_id":"mock-office-lamp-01","on":true,"on":false}')
            ],
        )
    )
    assert not subject.propose_tool([{"role": "user", "content": "test"}], [WRITE]).ok


def test_nonfinite_number_does_not_pass_schema(adapter):
    schema = {
        "type": "object",
        "properties": {"weight": {"type": "number"}},
        "required": ["weight"],
        "additionalProperties": False,
    }
    subject, _ = adapter(response('{"weight":1e999}'))
    assert not subject.complete_json([{"role": "user", "content": "test"}], schema).ok
