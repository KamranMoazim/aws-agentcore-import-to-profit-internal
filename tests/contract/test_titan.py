"""Titan Text Embeddings V2 client against a recorded InvokeModel exchange (shape as documented)."""
import io
import json

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from integrations import titan
from tests.conftest import load_json

FX = load_json("bedrock/titan_embed_text_v2.json")


def client_returning(payload: dict, expected_body: str | None = None):
    c = boto3.client("bedrock-runtime", region_name="us-east-1")
    stub = Stubber(c)
    data = json.dumps(payload).encode()
    params = {"modelId": titan.MODEL_ID, "contentType": "application/json", "accept": "application/json"}
    if expected_body is not None:
        params["body"] = expected_body
    else:
        from botocore.stub import ANY
        params["body"] = ANY
    stub.add_response("invoke_model", {"body": StreamingBody(io.BytesIO(data), len(data)),
                                       "contentType": "application/json"}, params)
    stub.activate()
    return c, stub


def test_request_is_the_documented_body():
    e = titan.TitanEmbedder(None)
    assert json.loads(e.request_body(FX["request"]["inputText"])) == FX["request"]
    assert FX["modelId"] == titan.MODEL_ID


def test_embeds_and_counts_tokens():
    c, stub = client_returning(FX["response"], json.dumps(FX["request"]))
    e = titan.TitanEmbedder(c)
    vec = e.embed(FX["request"]["inputText"])
    assert len(vec) == 1024 and vec == FX["response"]["embeddingsByType"]["float"]
    assert e.tokens_used == FX["response"]["inputTextTokenCount"]
    stub.assert_no_pending_responses()


def test_falls_back_to_the_plain_embedding_field():
    c, _ = client_returning({"embedding": FX["response"]["embedding"], "inputTextTokenCount": 3})
    assert len(titan.TitanEmbedder(c).embed("oak")) == 1024


@pytest.mark.parametrize("payload,message", [
    ({"embedding": [0.1] * 512}, "expected 1024"),
    ({"embedding": None}, "expected 1024"),
    ({"embedding": [0.1] * 1023 + [float("nan")]}, "finite"),
])
def test_a_wrong_answer_is_an_error_not_a_vector(payload, message):
    c, _ = client_returning(payload)
    with pytest.raises(titan.EmbeddingError, match=message):
        titan.TitanEmbedder(c).embed("oak")


def test_empty_and_oversized_text_never_reach_the_model():
    e = titan.TitanEmbedder(None)
    with pytest.raises(titan.EmbeddingError, match="empty"):
        e.request_body("   ")
    with pytest.raises(titan.EmbeddingError, match="characters"):
        e.request_body("x" * 50_001)


def test_only_the_dimensions_titan_offers():
    with pytest.raises(ValueError):
        titan.TitanEmbedder(None, dimensions=1536)


def test_vector_literal_is_pgvector_text_and_refuses_junk():
    assert titan.vector_literal([0.5, -0.25, 1e-9]) == "[0.5,-0.25,1e-09]"
    for bad in ([], [float("inf")], ["0.1"]):
        with pytest.raises(ValueError):
            titan.vector_literal(bad)


def test_throttling_surfaces_as_an_error_for_the_workflow_to_retry():
    c = boto3.client("bedrock-runtime", region_name="us-east-1")
    stub = Stubber(c)
    stub.add_client_error("invoke_model", "ThrottlingException", http_status_code=429)
    stub.activate()
    with pytest.raises(c.exceptions.ThrottlingException):
        titan.TitanEmbedder(c).embed("oak")
