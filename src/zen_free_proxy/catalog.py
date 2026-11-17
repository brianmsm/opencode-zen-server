"""Fail-closed allowlist built exclusively from the native OpenCode catalog."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


def normalize_model_id(model_id: str) -> str:
    name = model_id.strip()
    return name[len("opencode/") :] if name.startswith("opencode/") else name


def _zero(value: Any) -> bool:
    return (type(value) is int or (type(value) is float and math.isfinite(value))) and value == 0


def _free(cost: Any) -> bool:
    if not isinstance(cost, list) or not cost:
        return False
    if not any(isinstance(tier, dict) and "tier" not in tier for tier in cost):
        return False
    for tier in cost:
        if not isinstance(tier, dict) or not _zero(tier.get("input")) or not _zero(tier.get("output")):
            return False
        cache = tier.get("cache")
        if not isinstance(cache, dict) or not _zero(cache.get("read")) or not _zero(cache.get("write")):
            return False
        # New billing dimensions must not accidentally authorize a paid model.
        if set(tier) - {"tier", "input", "output", "cache"} or set(cache) - {"read", "write"}:
            return False
        if "tier" in tier:
            condition = tier["tier"]
            if (
                not isinstance(condition, dict)
                or set(condition) != {"type", "size"}
                or condition["type"] != "context"
                or type(condition["size"]) is not int
                or condition["size"] < 0
            ):
                return False
    return True


def _paid(cost: Any) -> bool:
    if isinstance(cost, dict):
        return any(_paid(v) for k, v in cost.items() if k != "tier")
    if isinstance(cost, list):
        return any(_paid(v) for v in cost)
    return (type(cost) is int or (type(cost) is float and math.isfinite(cost))) and cost > 0


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    id: str
    kind: str
    created: int
    meta: dict[str, Any]
    package: str | None = None
    compatibility: Any = None

    @property
    def model_ref(self) -> dict[str, str]:
        return {"id": self.id, "providerID": "opencode"}

    def to_openai(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "object": "model",
            "kind": self.kind,
            "created": self.created,
            "owned_by": "opencode",
            **self.meta,
        }


class Catalog:
    def __init__(self, fallback_created: int = 0) -> None:
        self._created = fallback_created
        self.clear()

    def clear(self) -> None:
        self._entries: dict[str, CatalogEntry] = {}
        self._upstream: set[str] = set()
        self._priced: set[str] = set()

    def apply(self, models: list[dict[str, Any]]) -> None:
        self.clear()
        seen: set[str] = set()
        for model in models:
            if not isinstance(model, dict) or model.get("providerID") != "opencode":
                continue
            model_id = model.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            self._upstream.add(model_id)
            if model_id in seen:
                self._entries.pop(model_id, None)
                continue
            seen.add(model_id)
            if _paid(model.get("cost")):
                self._priced.add(model_id)
            if (
                model.get("enabled") is not True
                or model.get("type") not in ("chat", "decision")
                or not _free(model.get("cost"))
            ):
                continue
            meta: dict[str, Any] = {"name": model.get("name", model_id)}
            limit = model.get("limit", {})
            if isinstance(limit, dict):
                meta["limit"] = {
                    k: v
                    for k, v in limit.items()
                    if k in ("context", "input", "output") and type(v) is int and v > 0
                }
                for key in ("context_window", "context_length", "max_context_length"):
                    if "context" in meta["limit"]:
                        meta[key] = meta["limit"]["context"]
                if "input" in meta["limit"]:
                    meta["max_input_tokens"] = meta["limit"]["input"]
                if "output" in meta["limit"]:
                    meta["max_tokens"] = meta["max_output_tokens"] = meta["limit"]["output"]
            capabilities = model.get("capabilities")
            if isinstance(capabilities, dict):
                meta["capabilities"] = capabilities
                if isinstance(capabilities.get("input"), list):
                    meta["modalities"] = capabilities["input"]
            timestamp = model.get("time")
            released = (
                timestamp.get("released", self._created) if isinstance(timestamp, dict) else self._created
            )
            if (
                type(released) not in (int, float)
                or (type(released) is float and not math.isfinite(released))
                or released < 0
            ):
                released = self._created
            self._entries[model_id] = CatalogEntry(
                model_id,
                model["type"],
                released,
                meta,
                model.get("package"),
                model.get("compatibility"),
            )

    def is_paid(self, model_id: object) -> bool:
        return isinstance(model_id, str) and model_id in self._priced

    def evict(self, model_id: object) -> None:
        """Drop a model the upstream no longer serves (e.g. deprecated between refreshes)."""
        if isinstance(model_id, str):
            self._entries.pop(model_id, None)

    def is_blocked(self, model_id: object) -> bool:
        return isinstance(model_id, str) and model_id in self._upstream and model_id not in self._entries

    def get(self, model_id: str) -> CatalogEntry | None:
        return self._entries.get(model_id)

    def ids(self) -> list[str]:
        return sorted(self._entries)

    def __contains__(self, model_id: object) -> bool:
        return isinstance(model_id, str) and model_id in self._entries

    def __iter__(self):
        return iter(self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)
