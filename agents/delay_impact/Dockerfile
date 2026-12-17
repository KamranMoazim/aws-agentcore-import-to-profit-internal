# Built from the repo root (see truemargin_stack/delays.py): the agent shares its contract with
# the Lambda that checks its answers, truemargin/logistics/delay_draft.py, and nothing else.
FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.13-slim
WORKDIR /app
COPY agents/delay_impact/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY truemargin/__init__.py truemargin/__init__.py
COPY truemargin/logistics/__init__.py truemargin/logistics/delay_draft.py truemargin/logistics/
COPY agents/delay_impact/main.py .
EXPOSE 8080
# day 28: ADOT sends the spans to CloudWatch (AgentCore Observability)
CMD ["opentelemetry-instrument", "python", "main.py"]
