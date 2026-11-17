import json
from copy import deepcopy

import pytest

from tests.test_catalog import model
from tests.test_upstream import FakeServer
from zen_free_proxy.config import Settings
from zen_free_proxy.native import NativeError
from zen_free_proxy.upstream import OpenCodeClient

QUESTIONS = {
    "safe": {"type": "noul", "instructions": "Is this read only?"},
    "kind": {"type": "choice", "instructions": "Classify.", "criteria": {"read": "Read", "write": None}},
    "risk": {"type": "score", "instructions": "Risk?", "criteria": ["None", "Mutation"]},
}
ANSWERS = [
    {"type": "predicate", "name": "safe", "probability": 0.73},
    {
        "type": "choice",
        "name": "kind",
        "choice": "read",
        "confidence": 0.8,
        "probabilities": [{"value": "read", "probability": 0.8}, {"value": "write", "probability": 0.2}],
    },
    {
        "type": "score",
        "name": "risk",
        "score": 0.25,
        "confidence": 0.75,
        "probabilities": [
            {"value": 0, "label": "None", "probability": 0.75},
            {"value": 1, "label": "Mutation", "probability": 0.25},
        ],
    },
]


def decision_client():
    client = OpenCodeClient(Settings(_env_file=None, use_keyring=False), server_factory=FakeServer)
    client.catalog.apply([model("jev", type="decision")])
    client.server.result = {
        "data": {
            "answers": deepcopy(ANSWERS),
            "cost": 0,
            "tokens": {"input": 13, "output": 5},
            "native": {"detail": "kept"},
        }
    }

    async def post(path, body):
        client.server.calls.append((path, body))
        return client.server.result

    client.server.post_json = post
    return client


@pytest.mark.asyncio
async def test_native_typed_decisions_preserve_probability_choice_score_usage():
    client = decision_client()
    state = {"operation": "read", "nested": [False, None, {"n": 2}]}
    result = await client.systemone({"model": "opencode/jev", "state": state, "questions": QUESTIONS})
    path, sent = client.server.calls[0]
    assert path == "/api/experimental/generate/decisions"
    assert sent["model"] == {"id": "jev", "providerID": "opencode"}
    assert sent["input"] == [{"type": "json", "value": state}]
    assert sent["questions"][0] == {"name": "safe", "type": "predicate", "instructions": "Is this read only?"}
    assert sent["questions"][1]["choices"] == [{"value": "read", "description": "Read"}, {"value": "write"}]
    assert sent["questions"][2]["levels"] == [{"label": "None"}, {"label": "Mutation"}]
    assert result["answers"]["safe"] == {"type": "noul", "noul": 0.73}
    assert result["answers"]["kind"]["choice"] == "read"
    assert result["answers"]["kind"]["probabilities"] == {"read": 0.8, "write": 0.2}
    assert result["answers"]["risk"]["score"] == 0.25
    assert result["answers"]["risk"]["probabilities"] == {"0": 0.75, "1": 0.25}
    assert result["usage"] == {"input_tokens": 13, "output_tokens": 5, "cost": 0}
    assert result["native"] == {"detail": "kept"}
    assert result["tokens"] == {"input": 13, "output": 5}


@pytest.mark.asyncio
async def test_object_instructions_and_predicate_rubric_are_not_discarded():
    client = decision_client()
    questions = deepcopy(QUESTIONS)
    questions["safe"]["instructions"] = {"question": "Is safe?", "scope": ["file", "network"]}
    questions["safe"]["criteria"] = {"true": "No mutations", "false": "Mutates state"}
    await client.systemone({"model": "jev", "state": None, "questions": questions})
    text = client.server.calls[0][1]["questions"][0]["instructions"]
    first, rubric = text.split("\n\nPredicate criteria (true/false): ")
    assert json.loads(first) == questions["safe"]["instructions"]
    assert json.loads(rubric) == questions["safe"]["criteria"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question",
    [
        {"type": "unknown", "instructions": "x"},
        {"type": "noul", "instructions": "x", "criteria": {"other": "x"}},
        {"type": "noul", "instructions": 1},
        {"type": "choice", "instructions": "x", "criteria": {"a": 1}},
        {"type": "score", "instructions": "x", "criteria": ["one"]},
        {"type": "score", "instructions": "x", "criteria": [1, 2]},
        {"type": "noul", "instructions": "x", "temperature": 1},
    ],
)
async def test_invalid_questions_rejected_before_native_call(question):
    client = decision_client()
    with pytest.raises(NativeError) as caught:
        await client.systemone({"model": "jev", "state": {}, "questions": {"q": question}})
    assert caught.value.status == 400
    assert client.server.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "wrong_name",
        "wrong_type",
        "boolean_probability",
        "boolean_index",
        "unknown_choice",
        "duplicate",
        "wrong_label",
    ],
)
async def test_malformed_native_answers_are_never_coerced(change):
    client = decision_client()
    answers = client.server.result["data"]["answers"]
    if change == "missing":
        answers.pop()
    elif change == "wrong_name":
        answers[0]["name"] = "other"
    elif change == "wrong_type":
        answers[0]["type"] = "score"
    elif change == "boolean_probability":
        answers[0]["probability"] = True
    elif change == "boolean_index":
        answers[2]["probabilities"][0]["value"] = False
    elif change == "unknown_choice":
        answers[1]["choice"] = True
    elif change == "duplicate":
        answers[1]["probabilities"][1]["value"] = "read"
    elif change == "wrong_label":
        answers[2]["probabilities"][0]["label"] = "different"
    with pytest.raises(NativeError) as caught:
        await client.systemone({"model": "jev", "state": {}, "questions": QUESTIONS})
    assert caught.value.status == 502
    assert len(client.server.calls) == 1


@pytest.mark.asyncio
async def test_question_error_and_unreported_usage_are_preserved_without_fabrication():
    client = decision_client()
    result = client.server.result["data"]
    result["answers"][0] = {"type": "error", "name": "safe", "reason": "refusal", "message": "Cannot answer"}
    del result["tokens"], result["cost"]
    response = await client.systemone({"model": "jev", "state": {}, "questions": QUESTIONS})
    assert response["answers"]["safe"] == {"type": "error", "reason": "refusal", "message": "Cannot answer"}
    assert "usage" not in response
    assert "cost" not in response
