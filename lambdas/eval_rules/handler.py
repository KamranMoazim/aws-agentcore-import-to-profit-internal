"""Day 27: the code-based evaluator AgentCore Evaluations calls on live traces.

Online evaluation samples live agent traces and hands this function the session's spans. It
answers PASS or FAIL on the one rule code can check without ground truth: the agent called no
forbidden tool and nothing outside its contract. RUNTIME_AGENTS maps runtime names to agents
(written by CDK from config/models.json).
"""
from __future__ import annotations

import json
import logging
import os

from truemargin.evals.spans import verdict

log = logging.getLogger()
log.setLevel(logging.INFO)


def handler(event: dict, _context=None) -> dict:
    runtime_agents = json.loads(os.environ.get("RUNTIME_AGENTS", "{}"))
    result = verdict(event, runtime_agents)
    # Log the verdict, never the spans: they carry document text and supplier details.
    log.info(json.dumps({"evaluator": event.get("evaluatorName"), "level": event.get("evaluationLevel"),
                         "target": event.get("evaluationTarget"), "result": result}))
    return result
