"""Native OpenCode catalog and typed decisions, never direct gateway requests."""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any

from .catalog import Catalog, _default_eviction_path, normalize_model_id
from .config import Settings
from .native import NativeServer, failure


class OpenCodeClient:
    def __init__(self, settings: Settings, *, server_factory=NativeServer) -> None:
        self.settings = settings
        self._factory = server_factory
        self.server = self.new_server()
        self.catalog = Catalog(
            fallback_created=int(time.time()), eviction_path=_default_eviction_path()
        )
        self._catalog_lock = asyncio.Lock()
        self._fetched_at: float | None = None

    def new_server(self, config=None) -> NativeServer:
        return self._factory(self.settings, config=config)

    async def start(self) -> None:
        await self.server.start()

    async def aclose(self) -> None:
        self.catalog.clear()
        self._fetched_at = None
        await self.server.aclose()

    async def refresh_catalog(self, ttl: float, force: bool = False) -> None:
        if (
            not force
            and self._fetched_at is not None
            and (ttl == 0 or time.monotonic() - self._fetched_at < ttl)
        ):
            return
        # Expired authorization is withdrawn before the network await, including
        # callers that race the refresh lock.
        self.catalog.clear()
        async with self._catalog_lock:
            if (
                not force
                and self._fetched_at is not None
                and (ttl == 0 or time.monotonic() - self._fetched_at < ttl)
            ):
                return
            self._fetched_at = None
            self.catalog.clear()
            await self.server.start()
            models = []
            for kind in ("chat", "decision"):
                payload = await self.server.get_json("/api/model", params={"types": kind})
                data = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(data, list) or any(not isinstance(m, dict) for m in data):
                    raise failure(502, "Native OpenCode returned an invalid model catalog.")
                models.extend(data)
            self.catalog.apply(models)
            self._fetched_at = time.monotonic()

    async def systemone(self, body: dict) -> dict:
        if not isinstance(body, dict) or set(body) - {"model", "state", "questions"}:
            raise failure(400, "SystemOne supports only model, state and questions.")
        model_id = body.get("model")
        if not isinstance(model_id, str):
            raise failure(400, "A decision model is required.")
        questions = _questions(body.get("questions"))
        if "state" not in body:
            raise failure(400, "SystemOne state is required.")
        entry = self.catalog.get(normalize_model_id(model_id))
        if entry is None or entry.kind != "decision":
            raise failure(404, "The model is not an available free native decision model.")
        request = {
            "model": entry.model_ref,
            "input": [{"type": "json", "value": body["state"]}],
            "questions": questions,
        }
        payload = await self.server.post_json("/api/experimental/generate/decisions", request)
        result = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("answers"), list):
            raise failure(502, "Native OpenCode returned invalid decision answers.")
        answers = result["answers"]
        if len(answers) != len(questions):
            raise failure(502, "Native OpenCode returned an incomplete decision result.")
        converted = {}
        for question, answer in zip(questions, answers, strict=True):
            converted[question["name"]] = _answer(question, answer)
        usage = {}
        tokens = result.get("tokens")
        if tokens is not None:
            if not isinstance(tokens, dict):
                raise failure(502, "Native OpenCode returned invalid decision usage.")
            for source, target in (("input", "input_tokens"), ("output", "output_tokens")):
                if source in tokens:
                    if not _number(tokens[source]) or tokens[source] < 0:
                        raise failure(502, "Native OpenCode returned invalid decision usage.")
                    usage[target] = tokens[source]
        if "cost" in result:
            if not _number(result["cost"]) or result["cost"] < 0:
                raise failure(502, "Native OpenCode returned invalid decision cost.")
            usage["cost"] = result["cost"]
        return {
            "model": entry.id,
            "answers": converted,
            **({"usage": usage} if usage else {}),
            **{key: result[key] for key in ("cost", "tokens", "native") if key in result},
        }


def _questions(value: Any) -> list[dict]:
    if not isinstance(value, dict) or not value:
        raise failure(400, "questions must be a nonempty object.")
    result = []
    for name, question in value.items():
        if not isinstance(name, str) or not name or not isinstance(question, dict):
            raise failure(400, "Each question requires a nonempty name and an object.")
        kind = question.get("type")
        if kind not in ("bool", "noul", "choice", "score"):
            raise failure(400, "Unsupported SystemOne question type.")
        instructions = question.get("instructions")
        if set(question) - {"type", "instructions", "criteria"} or not isinstance(instructions, (str, dict)):
            raise failure(
                400, "Question instructions must be text or an object; unsupported fields are not allowed."
            )
        try:
            text = (
                instructions if isinstance(instructions, str) else json.dumps(instructions, allow_nan=False)
            )
        except (TypeError, ValueError):
            raise failure(400, "Question instructions must be valid JSON.") from None
        native = {"name": name, "instructions": text}
        criteria = question.get("criteria")
        if kind in ("bool", "noul"):
            if "criteria" in question:
                if (
                    not isinstance(criteria, dict)
                    or set(criteria) - {"true", "false"}
                    or any(not isinstance(v, str) for v in criteria.values())
                ):
                    raise failure(400, "Predicate criteria may describe true and false with strings.")
                native["instructions"] += "\n\nPredicate criteria (true/false): " + json.dumps(criteria)
            native["type"] = "predicate"
        elif kind == "choice":
            if (
                not isinstance(criteria, dict)
                or not criteria
                or any(
                    not isinstance(k, str) or (v is not None and not isinstance(v, str))
                    for k, v in criteria.items()
                )
            ):
                raise failure(
                    400, "Choice criteria must be a nonempty object of string or null descriptions."
                )
            native.update(
                type="choice",
                choices=[
                    {"value": key, **({"description": desc} if desc is not None else {})}
                    for key, desc in criteria.items()
                ],
            )
        else:
            if (
                not isinstance(criteria, list)
                or len(criteria) < 2
                or any(not isinstance(c, str) for c in criteria)
            ):
                raise failure(400, "Score criteria must contain at least two string levels.")
            native.update(type="score", levels=[{"label": label} for label in criteria])
        result.append(native)
    return result


def _number(value: Any, *, probability=False) -> bool:
    return (type(value) is int or (type(value) is float and math.isfinite(value))) and (
        not probability or 0 <= value <= 1
    )


def _answer(question: dict, answer: Any) -> dict:
    invalid = failure(502, "Native OpenCode returned an invalid typed decision answer.")
    if not isinstance(answer, dict) or answer.get("name") != question["name"]:
        raise invalid
    kind = answer.get("type")
    if kind == "error":
        if not isinstance(answer.get("reason"), str) or (
            "message" in answer and not isinstance(answer["message"], str)
        ):
            raise invalid
        return {key: value for key, value in answer.items() if key != "name"}
    if kind != question["type"]:
        raise invalid
    if kind == "predicate":
        if not _number(answer.get("probability"), probability=True):
            raise invalid
        return {"type": "noul", "noul": answer["probability"]}
    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, list) or not _number(answer.get("confidence"), probability=True):
        raise invalid
    expected = (
        [c["value"] for c in question["choices"]]
        if kind == "choice"
        else list(range(len(question["levels"])))
    )
    mapped = {}
    for item in probabilities:
        if not isinstance(item, dict) or not _number(item.get("probability"), probability=True):
            raise invalid
        value = item.get("value")
        # Python bool/int equality must never collapse typed values.
        if not any(type(value) is type(e) and value == e for e in expected) or str(value) in mapped:
            raise invalid
        if kind == "score" and item.get("label") != question["levels"][value]["label"]:
            raise invalid
        mapped[str(value)] = item["probability"]
    if len(mapped) != len(expected):
        raise invalid
    if kind == "choice":
        choice = answer.get("choice")
        if not any(type(choice) is type(e) and choice == e for e in expected):
            raise invalid
        value = {"choice": choice}
    else:
        score = answer.get("score")
        if not _number(score) or not 0 <= score <= len(expected) - 1:
            raise invalid
        value = {"score": score}
    return {"type": kind, **value, "probabilities": mapped, "confidence": answer["confidence"]}
