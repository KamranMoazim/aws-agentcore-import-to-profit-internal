# AgentCore Runtime runs arm64 containers. Built and pushed by `cdk deploy`, not by synth.
FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bedrock.py gateway.py reviewer.py main.py ./
RUN useradd --uid 10001 agent
USER agent
EXPOSE 8080
CMD ["python", "main.py"]
