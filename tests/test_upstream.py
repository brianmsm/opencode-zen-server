import asyncio

import pytest

from tests.test_catalog import model
from zen_free_proxy.config import Settings
from zen_free_proxy.native import NativeError
from zen_free_proxy.upstream import OpenCodeClient


class FakeServer:
    def __init__(self, settings, *, config=None):
        self.settings, self.config = settings, config
        self.started = self.closed = False
        self.calls = []
        self.fail = False
        self.gate = None

    async def start(self):
        self.started = True

    async def aclose(self):
        self.closed = True

    async def get_json(self, path, params=None):
        self.calls.append((path, params))
        if self.gate:
            await self.gate.wait()
        if self.fail:
            raise NativeError(401, {"error": {"message": "Unauthorized"}})
        return {"data": [model(type=params["types"])] if params["types"] == "chat" else []}


@pytest.mark.asyncio
async def test_catalog_uses_only_native_types_and_reuses_fresh_snapshot():
    settings = Settings(_env_file=None, use_keyring=False)
    client = OpenCodeClient(settings, server_factory=FakeServer)
    await client.refresh_catalog(30)
    assert client.server.started
    assert client.catalog.ids() == ["free"]
    assert client.server.calls == [("/api/model", {"types": "chat"}), ("/api/model", {"types": "decision"})]
    await client.refresh_catalog(30)
    assert len(client.server.calls) == 2
    private = client.new_server(config={"model": "opencode/free"})
    assert private is not client.server
    assert private.config == {"model": "opencode/free"}
    await client.aclose()
    assert client.server.closed
    assert not client.catalog.ids()


@pytest.mark.asyncio
async def test_failed_refresh_clears_authorization_before_await_and_never_retries():
    client = OpenCodeClient(Settings(_env_file=None, use_keyring=False), server_factory=FakeServer)
    await client.refresh_catalog(30)
    client.server.fail = True
    client.server.gate = asyncio.Event()
    task = asyncio.create_task(client.refresh_catalog(30, force=True))
    await asyncio.sleep(0)
    assert client.catalog.ids() == []
    client.server.gate.set()
    with pytest.raises(NativeError) as caught:
        await task
    assert caught.value.status == 401
    assert len(client.server.calls) == 3
    assert client.catalog.ids() == []
    await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_refresh_only_fetches_one_complete_snapshot():
    client = OpenCodeClient(Settings(_env_file=None, use_keyring=False), server_factory=FakeServer)
    await asyncio.gather(*(client.refresh_catalog(30) for _ in range(5)))
    assert len(client.server.calls) == 2
    assert client.catalog.ids() == ["free"]


@pytest.mark.asyncio
async def test_malformed_native_catalog_is_not_accepted():
    client = OpenCodeClient(Settings(_env_file=None, use_keyring=False), server_factory=FakeServer)

    async def invalid(*args, **kwargs):
        return {"data": ["not a native model"]}

    client.server.get_json = invalid
    with pytest.raises(NativeError) as caught:
        await client.refresh_catalog(0)
    assert caught.value.status == 502
    assert client.catalog.ids() == []
