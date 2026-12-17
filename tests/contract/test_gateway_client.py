"""Day 5: the reviewer's MCP client against recorded Gateway responses (not captured live)."""
import json

import pytest
from botocore.credentials import Credentials

from agents.document_reviewer import gateway
from tests.conftest import FIXTURES

REC = FIXTURES / "agentcore"


class Recorded:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.sent = []

    def __call__(self, body, headers):
        self.sent.append((json.loads(body), headers))
        name = self.responses.pop(0)
        ctype = "text/event-stream" if name.endswith(".sse") else "application/json"
        return ctype, (REC / name).read_bytes()


def client(*responses):
    send = Recorded(*responses)
    return gateway.GatewayClient("https://gw.example/mcp", "us-east-1",
                                 credentials=Credentials("AKIDEXAMPLE", "secret"), send=send), send


def test_lists_tools_after_initialize_and_signs_every_request():
    c, send = client("initialize.json", "tools_list.json")
    tools = c.list()
    assert [t["name"] for t in tools] == ["reviewer-tools___get_document", "reviewer-tools___get_fields",
                                          "reviewer-tools___get_po"]
    assert [b["method"] for b, _ in send.sent] == ["initialize", "tools/list"]
    for _, headers in send.sent:
        assert "bedrock-agentcore" in headers["Authorization"] and "AKIDEXAMPLE" in headers["Authorization"]
        assert "X-Amz-Date" in headers


def test_reads_a_tool_result_sent_as_an_event_stream():
    c, send = client("initialize.json", "tools_call_get_fields.sse")
    out = c.call("reviewer-tools___get_fields", {"documentId": 12})
    assert out["untrustedContent"] is True and out["suspiciousText"][0]["kind"] == "ignore_instructions"
    assert send.sent[1][0]["params"] == {"name": "reviewer-tools___get_fields", "arguments": {"documentId": 12}}


def test_an_unknown_tool_is_a_protocol_error():
    c, _ = client("initialize.json", "tools_call_unknown_tool.json")
    with pytest.raises(gateway.GatewayError, match="Unknown tool"):
        c.call("reviewer-tools___approve_invoice", {"documentId": 12})


def test_a_failing_lambda_comes_back_as_an_error_payload():
    c, _ = client("initialize.json", "tools_call_lambda_error.json")
    assert c.call("reviewer-tools___get_document", {"documentId": 999}) == {"error": "document 999 not found"}


def test_event_stream_without_data_is_an_error():
    with pytest.raises(gateway.GatewayError):
        gateway.parse_response("text/event-stream", b"event: ping\n\n")
