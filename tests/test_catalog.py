from copy import deepcopy

import pytest

from zen_free_proxy.catalog import Catalog, normalize_model_id


def model(model_id="free", **overrides):
    return {
        "id": model_id,
        "providerID": "opencode",
        "type": "chat",
        "enabled": True,
        "name": "Free",
        "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
        "limit": {"context": 200000, "input": 180000, "output": 20000},
        "time": {"released": 12},
        "capabilities": {"input": ["text", "image"], "tools": True},
        "package": "@opencode/ai/providers/openai-compatible",
        "compatibility": {"maxTokensField": "max_tokens"},
        **overrides,
    }


def test_native_catalog_metadata_and_refs():
    catalog = Catalog()
    catalog.apply([model(), model("jev", type="decision")])
    entry = catalog.get("free")
    assert entry.model_ref == {"id": "free", "providerID": "opencode"}
    assert entry.package == "@opencode/ai/providers/openai-compatible"
    assert entry.compatibility == {"maxTokensField": "max_tokens"}
    assert entry.meta["capabilities"]["tools"] is True
    assert entry.to_openai()["context_window"] == 200000
    assert entry.to_openai()["max_tokens"] == 20000
    assert entry.to_openai()["modalities"] == ["text", "image"]
    assert catalog.get("jev").kind == "decision"
    assert len(catalog) == 2
    assert list(catalog)


@pytest.mark.parametrize(
    "cost",
    [
        None,
        [],
        {},
        [{"input": 0, "output": 0}],
        [{"input": False, "output": 0, "cache": {"read": 0, "write": 0}}],
        [{"input": "0", "output": 0, "cache": {"read": 0, "write": 0}}],
        [{"input": 0, "output": float("nan"), "cache": {"read": 0, "write": 0}}],
        [{"input": 0, "output": 0, "cache": {"read": 0}}],
        [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}, "audio": 1}],
    ],
)
def test_unknown_or_invalid_cost_never_authorizes(cost):
    catalog = Catalog()
    catalog.apply([model("looks-free", cost=cost)])
    assert catalog.ids() == []
    assert catalog.is_blocked("looks-free")


@pytest.mark.parametrize("dimension", ["input", "output", "read", "write"])
def test_every_tier_and_cache_price_must_be_zero(dimension):
    catalog = Catalog()
    cost = deepcopy(model()["cost"])
    second = deepcopy(cost[0])
    second["tier"] = {"type": "context", "size": 200000}
    if dimension in ("read", "write"):
        second["cache"][dimension] = 0.01
    else:
        second[dimension] = 0.01
    cost.append(second)
    catalog.apply([model(cost=cost)])
    assert catalog.ids() == []
    assert catalog.is_paid("free")
    second["input"] = second["output"] = 0
    second["cache"] = {"read": 0, "write": 0}
    catalog.apply([model(cost=cost)])
    assert catalog.ids() == ["free"]


@pytest.mark.parametrize(
    "override", [{"enabled": False}, {"enabled": 1}, {"type": "image"}, {"providerID": "other"}, {"cost": []}]
)
def test_native_provider_availability_and_type_are_required(override):
    catalog = Catalog()
    catalog.apply([model(**override)])
    assert catalog.ids() == []


def test_duplicates_fail_closed_and_refresh_revokes():
    catalog = Catalog()
    catalog.apply([model(), model(), model()])
    assert catalog.ids() == []
    catalog.apply([model()])
    assert "free" in catalog
    catalog.apply([])
    assert catalog.ids() == []


def test_only_native_prefix_is_normalized():
    assert normalize_model_id(" opencode/free ") == "free"
    assert normalize_model_id("zen/free") == "zen/free"


@pytest.mark.parametrize(
    "tier",
    [
        {"type": "unknown", "size": 10},
        {"type": "context", "size": True},
        {"type": "context", "size": 10, "multiplier": 1},
    ],
)
def test_unknown_context_conditions_fail_closed(tier):
    catalog = Catalog()
    cost = deepcopy(model()["cost"])
    cost.append({**deepcopy(cost[0]), "tier": tier})
    catalog.apply([model(cost=cost)])
    assert catalog.ids() == []


def test_conditional_prices_do_not_authorize_an_unknown_base_price():
    catalog = Catalog()
    tier = {**model()["cost"][0], "tier": {"type": "context", "size": 100}}
    catalog.apply([model(cost=[tier])])
    assert catalog.ids() == []


def test_eviction_persists_across_instances(tmp_path):
    path = tmp_path / "evicted-models.json"
    catalog = Catalog(eviction_path=path)
    catalog.apply([model("minimax-m3.1-flash-free")])
    catalog.evict("minimax-m3.1-flash-free")
    assert path.exists()
    fresh = Catalog(eviction_path=path)
    fresh.apply([model("minimax-m3.1-flash-free"), model("beam-free")])
    assert fresh.get("minimax-m3.1-flash-free") is None
    assert fresh.is_blocked("minimax-m3.1-flash-free")
    assert fresh.get("beam-free") is not None


def test_eviction_tolerates_missing_or_corrupt_state(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("not json")
    catalog = Catalog(eviction_path=path)
    catalog.apply([model()])
    assert catalog.get("free") is not None
    catalog.evict("free")
    assert catalog.get("free") is None
    assert catalog.is_blocked("free")
