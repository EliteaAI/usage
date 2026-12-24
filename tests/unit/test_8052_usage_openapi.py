"""The published OpenAPI contract of GET usage/usage (#8052).

External clients read this contract instead of the code, so it is checked against the code:
the payload keys _usage_state returns and what _redact really removes.
"""

import ast
import copy
import importlib.util
import pathlib
import re
import sys
import types
from unittest import mock

import pytest

USAGE_API = pathlib.Path(__file__).resolve().parents[2] / "api" / "v2" / "usage.py"

# Added to the payload by the handler, after _usage_state
HANDLER_FIELDS = {"tool_spend", "can_see_amounts"}


@pytest.fixture(scope="module")
def loaded():
    """(module, metadata passed to register_openapi)."""
    recorded = []

    def register_openapi(**metadata):
        recorded.append(metadata)
        return lambda func: func

    tools = types.ModuleType("tools")
    tools.api_tools = types.SimpleNamespace(
        APIModeHandler=object, APIBase=object,
        with_modes=lambda params: params, endpoint_metrics=lambda func: func,
    )
    tools.auth = types.SimpleNamespace(
        decorators=types.SimpleNamespace(check_api=lambda *a, **kw: (lambda func: func)),
    )
    tools.config = types.SimpleNamespace(DEFAULT_MODE="default")
    tools.rpc_tools = types.SimpleNamespace(RpcMixin=object)
    tools.register_openapi = register_openapi
    flask = types.ModuleType("flask")
    flask.request = types.SimpleNamespace(args={})
    #
    spec = importlib.util.spec_from_file_location("usage_openapi_under_test", USAGE_API)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"tools": tools, "flask": flask}):
        spec.loader.exec_module(module)
    #
    assert len(recorded) == 1
    return module, recorded[0]


@pytest.fixture(scope="module")
def operation(loaded):
    return loaded[1]


@pytest.fixture(scope="module")
def parameters(operation):
    return {param["name"]: param for param in operation["parameters"]}


@pytest.fixture(scope="module")
def body(operation):
    content = operation["responses"]["200"].get("content")
    assert content, "the 200 response publishes no body"
    return content["application/json"]


def _example(body, can_see_amounts):
    matches = [
        example["value"] for example in body["examples"].values()
        if example["value"]["can_see_amounts"] is can_see_amounts
    ]
    assert len(matches) == 1
    return matches[0]


def _payload_keys():
    """Keys of the dict literal _usage_state returns."""
    function = next(
        node for node in ast.parse(USAGE_API.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef) and node.name == "_usage_state"
    )
    returned = next(
        node.value for node in ast.walk(function)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)
    )
    return {key.value for key in returned.keys}


def test_listed_in_the_public_spec(operation):
    assert operation.get("available_to_users") is True


def test_not_an_mcp_tool(operation):
    assert not operation.get("mcp_tool", False)


def test_scope_values_and_default(parameters):
    schema = parameters["scope"]["schema"]
    assert schema["enum"] == ["project", "user"]
    assert schema["default"] == "project"


def test_period_is_an_optional_yyyymm(parameters):
    period = parameters["period"]
    assert period["in"] == "query"
    assert period["required"] is False
    pattern = period["schema"]["pattern"]
    assert re.search(pattern, "202612")
    for bad in ("2026", "202600", "202613", "2026-12"):
        assert not re.search(pattern, bad)


def test_error_responses_are_listed(operation):
    assert {"400", "401", "403"} <= set(operation["responses"])


def test_both_budget_error_codes_are_explained(operation):
    for code in ("project_budget_exceeded", "member_budget_exceeded"):
        assert code in operation["description"]


def test_schema_describes_exactly_the_payload(body):
    assert set(body["schema"]["properties"]) == _payload_keys() | HANDLER_FIELDS


def test_amount_fields_are_not_required(loaded, body):
    assert not set(loaded[0].AMOUNT_FIELDS) & set(body["schema"]["required"])


def test_full_example_covers_the_schema(body):
    assert set(_example(body, True)) == set(body["schema"]["properties"])


def test_redacted_example_is_what_redaction_returns(loaded, body):
    expected = loaded[0]._redact(copy.deepcopy(_example(body, True)))
    expected["can_see_amounts"] = False
    assert _example(body, False) == expected
