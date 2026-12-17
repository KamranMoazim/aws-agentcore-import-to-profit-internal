# Built from the repo root (see truemargin_stack/comms.py). The image holds the agent's contract and the
# letter rules it is told about, and nothing that reaches the database or sends email.
FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.13-slim
WORKDIR /app
COPY agents/supplier_comms/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY truemargin/__init__.py truemargin/money.py truemargin/
COPY truemargin/triage/__init__.py truemargin/triage/agent_contract.py truemargin/triage/
COPY truemargin/comms/__init__.py truemargin/comms/agent_contract.py truemargin/comms/letters.py truemargin/comms/
COPY agents/supplier_comms/main.py .
EXPOSE 8080
CMD ["python", "main.py"]
