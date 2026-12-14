from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from .parent_support import (
    CHILD_ID,
    CHILD_KEYS,
    CREDIT_ID,
    FLAG_KEY,
    PARENT_ID,
    PARENT_KEYS,
    Harness,
    balance,
    child_data,
    company_data,
    full_message,
    parent_data,
    partial_message,
    replicator_client,
)
from httpx import AsyncClient

from schematic.client import AsyncSchematic, AsyncSchematicConfig, CreditLeaseConfig
from schematic.datastream.types import DataStreamResp, EntityType, MessageType
from schematic.types import CheckFlagRequestBody, CheckFlagResponseData, RulesengineCompany


@pytest.fixture
async def harness() -> Any:
    h = await Harness().start()
    yield h
    await h.close()


class TestParentSubscription:
    async def test_child_subscribes_to_its_parent_by_id(self, harness: Harness) -> None:
        await harness.push(full_message(child_data()))

        await harness.await_request(PARENT_KEYS)

    async def test_children_naming_the_same_parent_request_it_once(self, harness: Harness) -> None:
        for i in range(5):
            await harness.push(full_message(company_data(f"comp_child_{i}", {"n": str(i)}, 1, PARENT_ID)))

        await harness.await_request(PARENT_KEYS)
        await asyncio.sleep(0.05)
        assert harness.requests.count(PARENT_KEYS) == 1

    async def test_handling_a_child_does_not_wait_for_the_parent(self, harness: Harness) -> None:
        with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 5_000):
            started = time.monotonic()
            await harness.push(full_message(child_data()))
            elapsed = time.monotonic() - started

        assert elapsed < 1
        await harness.await_request(PARENT_KEYS)

    async def test_child_whose_parent_is_cached_sends_no_request(self, harness: Harness) -> None:
        await harness.push(full_message(parent_data()))

        await harness.push(full_message(child_data()))
        await asyncio.sleep(0.05)

        assert harness.requests == []

    async def test_parent_with_no_child_referencing_it_is_just_cached(self, harness: Harness) -> None:
        await harness.push(full_message(parent_data()))

        assert harness.requests == []
        assert balance(await harness.client.get_cached_company(PARENT_KEYS)) == 100

    async def test_company_without_a_parent_subscribes_to_nothing(self, harness: Harness) -> None:
        await harness.push(full_message(child_data(parent_id=None)))
        await asyncio.sleep(0.05)

        assert harness.requests == []

    async def test_close_cancels_a_pending_parent_fetch(self) -> None:
        h = await Harness().start()
        with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 5_000):
            await h.push(full_message(child_data()))
            await h.await_request(PARENT_KEYS)

            await h.close()

        assert h.client._parent_fetches == {}


class TestCompanyById:
    async def test_id_keys_read_the_cache_by_id(self, harness: Harness) -> None:
        await harness.push(full_message(parent_data()))

        cached = await harness.client.get_cached_company({"id": PARENT_ID})

        assert cached is not None and cached.id == PARENT_ID

    async def test_company_without_entity_keys_is_cached_by_id(self) -> None:
        keyless = "comp_keyless"
        h = await Harness(lambda keys: company_data(keyless, {}, 0) if keys == {"id": keyless} else None).start()
        try:
            company = await h.client.get_company({"id": keyless})

            assert company.id == keyless
            cached = await h.client.get_cached_company({"id": keyless})
            assert cached is not None and cached.id == keyless
        finally:
            await h.close()

    async def test_an_id_key_without_the_comp_prefix_is_an_entity_key(self, harness: Harness) -> None:
        await harness.push(full_message(company_data("comp_acme", {"id": "acme"}, 0)))

        cached = await harness.client.get_cached_company({"id": "acme"})

        assert cached is not None and cached.id == "comp_acme"


class TestCheckFlagWithParent:
    async def test_check_hands_the_engine_the_cached_parent(self, harness: Harness) -> None:
        await harness.push_child_and_parent()

        await harness.check()

        check = harness.engine.checks[-1]
        assert check["company"].id == CHILD_ID
        assert balance(check["company"]) == 2
        assert harness.engine.last_parent is not None
        assert harness.engine.last_parent.id == PARENT_ID

    async def test_check_fetches_a_parent_the_cache_lacks(self) -> None:
        h = await Harness(lambda keys: parent_data() if keys == PARENT_KEYS else None).start()
        try:
            await h.client._cache_company(RulesengineCompany.model_validate(child_data()))

            await h.check()

            assert PARENT_KEYS in h.requests
            assert h.engine.last_parent is not None and h.engine.last_parent.id == PARENT_ID
        finally:
            await h.close()

    async def test_check_fails_when_the_parent_times_out(self, harness: Harness) -> None:
        with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 50):
            await harness.push(full_message(child_data()))
            await harness.await_cached(CHILD_KEYS)

            with pytest.raises(RuntimeError, match=PARENT_ID):
                await harness.check()

        assert harness.engine.checks == []

    async def test_check_fails_when_the_server_answers_the_parent_with_an_error(self) -> None:
        h = await Harness().start()
        try:
            await h.push(full_message(child_data()))
            await h.await_request(PARENT_KEYS)
            check = asyncio.ensure_future(h.check())
            await asyncio.sleep(0.01)

            await h.push(
                DataStreamResp(
                    data={"error": "not found", "keys": PARENT_KEYS, "entity_type": EntityType.COMPANY.value},
                    entity_type=EntityType.COMPANY.value,
                    message_type=MessageType.ERROR.value,
                )
            )

            with pytest.raises(RuntimeError, match=PARENT_ID):
                await asyncio.wait_for(check, timeout=1)
        finally:
            await h.close()

    async def test_check_fails_when_disconnected_and_the_parent_is_not_cached(self, harness: Harness) -> None:
        await harness.client._cache_company(RulesengineCompany.model_validate(child_data()))
        harness.client._ws_client.is_connected = MagicMock(return_value=False)  # type: ignore[union-attr, method-assign]

        with pytest.raises(RuntimeError, match="not connected"):
            await harness.check()

    async def test_company_without_a_parent_is_evaluated_as_before(self, harness: Harness) -> None:
        await harness.push(full_message(child_data(parent_id=None)))

        await harness.check()

        assert harness.engine.checks[-1]["kwargs"] == {}
        assert harness.engine.merges == []

    async def test_parent_partial_reaches_the_next_check(self, harness: Harness) -> None:
        await harness.push_child_and_parent()

        await harness.push(partial_message(PARENT_ID, {"credit_balances": {CREDIT_ID: 1}}))
        await harness.check()

        assert balance(harness.engine.last_parent) == 1


class TestChildParentChanges:
    async def test_partial_setting_parent_id_subscribes(self, harness: Harness) -> None:
        await harness.push(full_message(child_data(parent_id=None)))

        await harness.push(partial_message(CHILD_ID, {"parent_id": PARENT_ID}))

        await harness.await_request(PARENT_KEYS)
        assert getattr(await harness.stored(CHILD_ID), "parent_id") == PARENT_ID

    async def test_partial_changing_parent_id_pools_the_new_parent(self, harness: Harness) -> None:
        other = "comp_parent_2"
        await harness.push_child_and_parent()

        await harness.push(partial_message(CHILD_ID, {"parent_id": other}))
        await harness.await_request({"id": other})
        await harness.push(full_message(parent_data(1, other)))
        await harness.await_cached({"id": other})
        await harness.check()

        assert harness.engine.last_parent is not None and harness.engine.last_parent.id == other

    async def test_partial_clearing_parent_id_evaluates_own_credits(self, harness: Harness) -> None:
        await harness.push_child_and_parent()

        await harness.push(partial_message(CHILD_ID, {"parent_id": None}))
        await harness.check()

        assert harness.engine.last_parent is None
        assert getattr(await harness.stored(CHILD_ID), "parent_id", None) is None

    async def test_full_message_moving_to_another_parent_pools_the_new_parent(self, harness: Harness) -> None:
        other = "comp_parent_2"
        await harness.push_child_and_parent()

        await harness.push(full_message(child_data(parent_id=other)))
        await harness.await_request({"id": other})
        await harness.push(full_message(parent_data(1, other)))
        await harness.await_cached({"id": other})
        await harness.check()

        assert harness.engine.last_parent is not None and harness.engine.last_parent.id == other

    async def test_full_message_dropping_the_parent_evaluates_own_credits(self, harness: Harness) -> None:
        await harness.push_child_and_parent()

        await harness.push(full_message(child_data(parent_id=None)))
        await harness.check()

        assert harness.engine.last_parent is None
        assert harness.engine.checks[-1]["kwargs"] == {}


class TestCompanyAccessors:
    async def test_get_company_pools_the_parent_and_the_cache_keeps_own_figures(self, harness: Harness) -> None:
        await harness.push_child_and_parent()

        merged = await harness.client.get_company(CHILD_KEYS)

        assert balance(merged) == 102
        assert getattr(merged, "parent_id", None) is None
        stored = await harness.stored(CHILD_ID)
        assert balance(stored) == 2
        assert getattr(stored, "parent_id") == PARENT_ID

    async def test_get_company_without_parent_returns_own_figures(self, harness: Harness) -> None:
        await harness.push_child_and_parent()

        own = await harness.client.get_company_without_parent(CHILD_KEYS)

        assert balance(own) == 2
        assert harness.engine.merges == []

    async def test_get_company_fails_when_the_parent_times_out(self, harness: Harness) -> None:
        with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 50):
            await harness.push(full_message(child_data()))
            await harness.await_cached(CHILD_KEYS)

            with pytest.raises(RuntimeError, match=PARENT_ID):
                await harness.client.get_company(CHILD_KEYS)

    async def test_get_cached_company_pools_only_a_cached_parent(self) -> None:
        h = await Harness().start()
        try:
            with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 5_000):
                await h.push(full_message(child_data()))
                assert balance(await h.client.get_cached_company(CHILD_KEYS)) == 2

                await h.push(full_message(parent_data()))
                assert balance(await h.client.get_cached_company(CHILD_KEYS)) == 102
        finally:
            await h.close()


class TestReplicatorMode:
    async def test_merges_a_cached_parent(self) -> None:
        client, engine = replicator_client(child_data(), parent_data())

        await client.check_flag(CheckFlagRequestBody(company={"id": CHILD_ID}), FLAG_KEY)

        assert engine.last_parent is not None and engine.last_parent.id == PARENT_ID
        assert balance(await client.get_company({"id": CHILD_ID})) == 102

    async def test_keeps_own_credits_without_a_cached_parent(self, caplog: pytest.LogCaptureFixture) -> None:
        client, engine = replicator_client(child_data())

        with caplog.at_level(logging.DEBUG, logger="test_parent_companies"):
            await client.check_flag(CheckFlagRequestBody(company={"id": CHILD_ID}), FLAG_KEY)

        assert engine.last_parent is None
        assert balance(await client.get_company({"id": CHILD_ID})) == 2
        assert any(PARENT_ID in r.getMessage() and r.levelno == logging.DEBUG for r in caplog.records)

    async def test_never_subscribes_to_a_parent(self) -> None:
        client, _ = replicator_client()

        await client._handle_message(full_message(child_data()))

        assert client._parent_fetches == {}


class TestSchematicFallback:
    def _schematic(self, harness: Harness) -> AsyncSchematic:
        client = AsyncSchematic(
            "test_key",
            AsyncSchematicConfig(
                event_buffer_period=1,
                logger=MagicMock(),
                httpx_client=MagicMock(spec=AsyncClient),
                use_datastream=True,
            ),
        )
        client._datastream_client = harness.client
        client.features.check_flag = AsyncMock(  # type: ignore[method-assign]
            return_value=MagicMock(data=CheckFlagResponseData(value=True, flag=FLAG_KEY, reason="api"))
        )
        client.features.check_flags = AsyncMock(  # type: ignore[method-assign]
            return_value=MagicMock(
                data=MagicMock(flags=[CheckFlagResponseData(value=True, flag=FLAG_KEY, reason="api")])
            )
        )
        client.flag_check_cache_providers = []
        return client

    async def test_check_flag_and_check_flags_fall_back_to_the_api_when_the_parent_times_out(
        self, harness: Harness
    ) -> None:
        schematic = self._schematic(harness)
        try:
            with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 50):
                await harness.push(full_message(child_data()))
                await harness.await_cached(CHILD_KEYS)

                single = await schematic.check_flag_with_entitlement(FLAG_KEY, company=CHILD_KEYS)
                bulk = await schematic.check_flags([FLAG_KEY], company=CHILD_KEYS)

            assert single.reason == "api"
            assert [r.reason for r in bulk] == ["api"]
            schematic.features.check_flag.assert_awaited_once()  # type: ignore[attr-defined]
            schematic.features.check_flags.assert_awaited_once()  # type: ignore[attr-defined]
            assert harness.engine.checks == []
        finally:
            await schematic.event_buffer.stop()


class TestPrewarm:
    async def test_prewarm_does_not_wait_on_the_parent(self) -> None:
        h = await Harness(lambda keys: child_data() if keys == CHILD_KEYS else None).start()
        schematic = AsyncSchematic(
            "test_key",
            AsyncSchematicConfig(
                event_buffer_period=1,
                logger=MagicMock(),
                httpx_client=MagicMock(spec=AsyncClient),
                use_datastream=True,
                credit_leases=CreditLeaseConfig(default_lease_size=1000.0, sweep_interval=60.0),
            ),
        )
        schematic._datastream_client = h.client
        schematic.credits.acquire_credit_lease = AsyncMock(  # type: ignore[method-assign]
            return_value=MagicMock(
                data=MagicMock(
                    id="lse_1",
                    company_id=CHILD_ID,
                    credit_type_id=CREDIT_ID,
                    granted_amount=1000.0,
                    expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=300),
                )
            )
        )
        try:
            with patch("schematic.datastream.datastream_client.RESOURCE_TIMEOUT_MS", 5_000):
                started = time.monotonic()
                await schematic.prewarm(CHILD_KEYS, [CREDIT_ID])
                elapsed = time.monotonic() - started

            assert elapsed < 1
            schematic.credits.acquire_credit_lease.assert_awaited_once()  # type: ignore[attr-defined]
            kwargs = schematic.credits.acquire_credit_lease.call_args.kwargs  # type: ignore[attr-defined]
            assert kwargs["company_id"] == CHILD_ID
            assert PARENT_KEYS in h.requests
        finally:
            if schematic._lease_manager is not None:
                await schematic._lease_manager._drain_background()
            await schematic.event_buffer.stop()
            await h.close()
