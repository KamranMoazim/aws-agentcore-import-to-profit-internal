"""AgentCore Runtime entry point: the HTTP contract is POST /invocations and GET /ping on 8080.

Standard library only, so the container needs nothing but boto3 for SigV4 and Converse.
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from . import bedrock, gateway, reviewer
except ImportError:          # inside the container the files sit side by side
    import bedrock, gateway, reviewer  # type: ignore  # noqa: E401


def run(body: bytes, *, model=None, tools=None) -> dict:
    document_id = reviewer.parse_payload(body)
    model = model or bedrock.ConverseModel(model_id=os.environ.get("MODEL_ID", bedrock.MODEL_ID))
    tools = tools or gateway.GatewayClient(os.environ["GATEWAY_URL"], os.environ.get("AWS_REGION", "us-east-1"))
    return reviewer.review(document_id, model, tools).as_json()


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, data: dict) -> None:
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/ping":
            self._reply(200, {"status": "Healthy"})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/invocations":
            return self._reply(404, {"error": "not found"})
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            self._reply(200, run(body))
        except ValueError as e:
            self._reply(400, {"error": str(e)})

    def log_message(self, fmt, *args):     # one line per request to stdout, which goes to CloudWatch
        print(json.dumps({"path": self.path, "message": fmt % args}))


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
