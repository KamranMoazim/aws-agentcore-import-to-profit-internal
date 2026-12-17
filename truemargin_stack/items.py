"""Day 4: who may call the embedding model, and nothing else on Bedrock."""
from __future__ import annotations

from aws_cdk import Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_

from integrations.titan import MODEL_ID


def embed_model_arn(stack: Stack, model_id: str = MODEL_ID) -> str:
    return f"arn:aws:bedrock:{stack.region}::foundation-model/{model_id}"


def grant_embeddings(fn: lambda_.Function, model_id: str = MODEL_ID) -> None:
    """InvokeModel on Titan Text Embeddings V2 in this region. Not Converse, not any other model."""
    fn.add_environment("EMBED_MODEL_ID", model_id)
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["bedrock:InvokeModel"], resources=[embed_model_arn(Stack.of(fn), model_id)]))
