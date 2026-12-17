"""A minimal MCP client for the AgentCore Gateway, signed with SigV4.

The Gateway speaks MCP (JSON-RPC 2.0 over streamable HTTP). With the IAM authorizer every
request is signed for the service `bedrock-agentcore` with the Runtime's own role, so no token is
stored anywhere. Three methods are used: initialize, tools/list and tools/call. A response may
come back as plain JSON or as one server-sent event; both are read.

Shapes follow the MCP specification (2025-06-18) and the AgentCore Gateway developer guide. The
recorded responses in tests/fixtures/agentcore/ were written from those documents, not captured
from a live Gateway.
"""
from __future__ import annotations

import itertools
import json
import urllib.request

PROTOCOL_VERSION = "2025-06-18"


class GatewayError(RuntimeError):
    pass


def parse_response(content_type: str, body: bytes) -> dict:
    text = body.decode("utf-8")
    if "text/event-stream" in (content_type or ""):
        data = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        if not data:
            raise GatewayError("event stream had no data")
        return json.loads(data[-1])
    return json.loads(text)


def tool_payload(result: dict):
    """tools/call result -> the tool's JSON. Lambda targets return their output as one text item."""
    if result.get("isError"):
        texts = [c.get("text", "") for c in result.get("content", [])]
        return {"error": " ".join(texts) or "tool failed"}
    if "structuredContent" in result:
        return result["structuredContent"]
    for c in result.get("content", []):
        if c.get("type") == "text":
            try:
                return json.loads(c["text"])
            except json.JSONDecodeError:
                return {"text": c["text"]}
    return {}


class GatewayClient:
    def __init__(self, url: str, region: str, *, credentials=None, send=None):
        self.url, self.region = url, region
        self._credentials = credentials
        self._send = send or self._http
        self._ids = itertools.count(1)
        self._ready = False

    def _sign(self, body: bytes) -> dict:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        creds = self._credentials
        if creds is None:
            import boto3
            creds = boto3.Session().get_credentials().get_frozen_credentials()
        req = AWSRequest(method="POST", url=self.url, data=body,
                         headers={"Content-Type": "application/json",
                                  "Accept": "application/json, text/event-stream"})
        SigV4Auth(creds, "bedrock-agentcore", self.region).add_auth(req)
        return dict(req.headers.items())

    def _http(self, body: bytes, headers: dict) -> tuple[str, bytes]:
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.headers.get("Content-Type", ""), resp.read()

    def rpc(self, method: str, params: dict | None = None) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                           "params": params or {}}).encode()
        content_type, raw = self._send(body, self._sign(body))
        msg = parse_response(content_type, raw)
        if "error" in msg:
            raise GatewayError(f"{method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result", {})

    def _init(self) -> None:
        if not self._ready:
            self.rpc("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                    "clientInfo": {"name": "truemargin-document-reviewer", "version": "5"}})
            self._ready = True

    def list(self) -> list[dict]:
        self._init()
        tools, cursor = [], None
        while True:
            result = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools", []))
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    def call(self, name: str, arguments: dict):
        self._init()
        return tool_payload(self.rpc("tools/call", {"name": name, "arguments": arguments}))
