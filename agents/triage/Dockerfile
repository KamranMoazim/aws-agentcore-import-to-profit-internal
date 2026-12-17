# Built from the repo root (see truemargin_stack/triage.py). The image holds the agent's contract
# (truemargin/triage/agent_contract.py, memory_rules.py) and nothing that reaches the database.
FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.13-slim
WORKDIR /app
COPY agents/triage/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY truemargin/__init__.py truemargin/__init__.py
COPY truemargin/triage/__init__.py truemargin/triage/agent_contract.py truemargin/triage/memory_rules.py truemargin/triage/
COPY agents/triage/main.py .
EXPOSE 8080
# day 28: ADOT sends the spans to CloudWatch (AgentCore Observability)
CMD ["opentelemetry-instrument", "python", "main.py"]
