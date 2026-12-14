from __future__ import annotations

import json
from typing import Any, Dict, Optional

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
    flag_data,
    full_message,
    parent_data,
    partial_message,
    replicator_client,
)

from schematic.datastream.rules_engine import RulesEngineClient, _strip_none
from schematic.types import CheckFlagRequestBody, RulesengineCompany, RulesengineFlag

wasmtime = pytest.importorskip("wasmtime", reason="wasmtime not installed")

OTHER_CREDIT = "cred_other"


def credit_entitlement(
    remaining: float,
    reserved: float,
    total: Optional[float] = None,
    used: Optional[float] = None,
) -> Dict[str, Any]:
    entitlement: Dict[str, Any] = {
        "credit_id": CREDIT_ID,
        "credit_remaining": remaining,
        "credit_reserved": reserved,
        "credit_settled": remaining + reserved,
        "feature_id": "feat_1",
        "feature_key": "feature-1",
        "value_type": "credit",
    }
    if total is not None:
        entitlement["credit_total"] = total
    if used is not None:
        entitlement["credit_used"] = used
    return entitlement


def child(balance: float, entitlement: Dict[str, Any], **extra: Any) -> RulesengineCompany:
    data = company_data(CHILD_ID, {"company_id": "child"}, balance, PARENT_ID)
    data["credit_balances"][OTHER_CREDIT] = 12
    data["entitlements"] = [entitlement]
    data.update(extra)
    return RulesengineCompany.model_validate(data)


def parent(balance: float, total: Optional[float] = None, **extra: Any) -> RulesengineCompany:
    data = company_data(PARENT_ID, {"company_id": "parent"}, balance)
    data["entitlements"] = [credit_entitlement(balance, 0, total, 0)]
    data.update(extra)
    return RulesengineCompany.model_validate(data)


def entitlement_of(company: RulesengineCompany) -> Any:
    assert company.entitlements
    return company.entitlements[0]


@pytest.fixture
async def engine() -> RulesEngineClient:
    client = RulesEngineClient()
    await client.initialize()
    return client


class TestMergeParent:
    def test_pools_the_parent_balance_into_the_child(self, engine: RulesEngineClient) -> None:
        merged = engine.merge_parent(child(10, credit_entitlement(10, 5)), parent(100))

        assert merged.credit_balances == {CREDIT_ID: 110, OTHER_CREDIT: 12}
        ent = entitlement_of(merged)
        assert ent.credit_remaining == 110
        assert ent.credit_reserved == 5
        assert ent.credit_settled == 115
        assert ent.credit_total is None
        assert ent.credit_used is None
        assert getattr(merged, "parent_id", None) is None

    @pytest.mark.parametrize(
        "child_total, child_used, parent_total, want_total, want_used",
        [
            pytest.param(50.0, 40.0, 300.0, 350.0, 240.0, id="both carry a total"),
            pytest.param(10.0, 0.0, 100.0, 110.0, 0.0, id="both carry a total and the pool is unspent"),
            pytest.param(None, 40.0, None, None, 40.0, id="neither carries a total"),
            pytest.param(50.0, 40.0, None, 50.0, 40.0, id="only the child carries a total"),
            pytest.param(None, 40.0, 300.0, 300.0, 40.0, id="only the parent carries a total"),
            pytest.param(50.0, None, 300.0, 350.0, None, id="child without credit used"),
        ],
    )
    def test_credit_total_and_used(
        self,
        engine: RulesEngineClient,
        child_total: Optional[float],
        child_used: Optional[float],
        parent_total: Optional[float],
        want_total: Optional[float],
        want_used: Optional[float],
    ) -> None:
        merged = engine.merge_parent(
            child(10, credit_entitlement(10, 5, child_total, child_used)), parent(100, parent_total)
        )

        ent = entitlement_of(merged)
        assert ent.credit_remaining == 110
        assert ent.credit_settled == 115
        assert ent.credit_total == want_total
        assert ent.credit_used == want_used

    @pytest.mark.parametrize("parent_balance", [0, -20])
    def test_parent_at_or_below_zero_shares_nothing(self, engine: RulesEngineClient, parent_balance: float) -> None:
        own = child(10, credit_entitlement(10, 5, 50, 40))
        own = own.model_copy(update={"credit_balances": {OTHER_CREDIT: 12}})

        merged = engine.merge_parent(own, parent(parent_balance, 300))

        assert CREDIT_ID not in merged.credit_balances
        ent = entitlement_of(merged)
        assert (ent.credit_remaining, ent.credit_settled, ent.credit_total, ent.credit_used) == (10, 15, 50, 40)

    def test_parent_holding_only_packs_shares(self, engine: RulesEngineClient) -> None:
        pack_parent = parent(
            100,
            subscription={
                "id": "sub_parent",
                "period_start": "2026-12-01T00:00:00Z",
                "period_end": "2027-01-01T00:00:00Z",
            },
        )
        assert pack_parent.base_plan_id is None and not pack_parent.plan_ids and not pack_parent.plan_version_ids

        merged = engine.merge_parent(child(10, credit_entitlement(10, 5)), pack_parent)

        assert merged.credit_balances[CREDIT_ID] == 110
        assert entitlement_of(merged).credit_remaining == 110

    def test_inserts_a_credit_the_child_lacks(self, engine: RulesEngineClient) -> None:
        bare = RulesengineCompany.model_validate(
            {**company_data(CHILD_ID, {}, 0, PARENT_ID), "credit_balances": {}, "entitlements": []}
        )

        merged = engine.merge_parent(bare, parent(100))

        assert merged.credit_balances == {CREDIT_ID: 100}
        assert not merged.entitlements

    def test_pools_every_credit_the_parent_holds(self, engine: RulesEngineClient) -> None:
        rich_parent = parent(100)
        rich_parent = rich_parent.model_copy(
            update={"credit_balances": {CREDIT_ID: 100, OTHER_CREDIT: 40, "cred_parent_only": 70}}
        )

        merged = engine.merge_parent(child(10, credit_entitlement(10, 5)), rich_parent)

        assert merged.credit_balances == {CREDIT_ID: 110, OTHER_CREDIT: 52, "cred_parent_only": 70}

    def test_clears_parent_id_so_a_second_merge_is_a_no_op(self, engine: RulesEngineClient) -> None:
        own = child(10, credit_entitlement(10, 5, 50, 40))
        the_parent = parent(100, 300)

        merged = engine.merge_parent(own, the_parent)
        again = engine.merge_parent(merged, the_parent)

        assert getattr(merged, "parent_id", None) is None
        assert getattr(own, "parent_id") == PARENT_ID
        assert again.credit_balances == merged.credit_balances
        ent = entitlement_of(again)
        assert (ent.credit_remaining, ent.credit_settled, ent.credit_total, ent.credit_used) == (110, 115, 350, 240)

    def test_leaves_the_child_unchanged(self, engine: RulesEngineClient) -> None:
        own = child(10, credit_entitlement(10, 5, 50, 40))
        before = own.model_dump()

        merged = engine.merge_parent(own, parent(100, 300))

        assert merged.credit_balances[CREDIT_ID] == 110
        assert own.model_dump() == before

    def test_refuses_a_parent_the_child_does_not_name(self, engine: RulesEngineClient) -> None:
        stranger = parent(100).model_copy(update={"id": "comp_stranger"})

        with pytest.raises(RuntimeError, match="mergeParentCombined"):
            engine.merge_parent(child(10, credit_entitlement(10, 5)), stranger)

    def test_round_trips_everything_but_the_credit_figures(self, engine: RulesEngineClient) -> None:
        own = RulesengineCompany.model_validate(
            {
                **company_data(CHILD_ID, {"company_id": "child", "Email": "A@B.co"}, 10, PARENT_ID),
                "base_plan_id": "plan_1",
                "plan_ids": ["plan_1"],
                "plan_version_ids": ["plv_1"],
                "billing_product_ids": ["bp_1"],
                "metrics": [
                    {
                        "account_id": "acc_1",
                        "environment_id": "env_1",
                        "company_id": CHILD_ID,
                        "event_subtype": "api-calls",
                        "period": "current_month",
                        "month_reset": "first_of_month",
                        "value": 7,
                        "created_at": "2026-12-01T00:00:00Z",
                    }
                ],
                "traits": [{"value": "gold"}],
            }
        )
        empty_parent = parent(0).model_copy(update={"credit_balances": {}})

        merged = engine.merge_parent(own, empty_parent)

        want = _strip_none(own.model_dump(mode="json"))
        want.pop("parent_id")
        got = _strip_none(merged.model_dump(mode="json"))
        for default_key in ("credit_postpaid", "credit_spend_policies"):
            if default_key not in want and not got.get(default_key):
                got.pop(default_key, None)
        assert got == want


class TestCheckFlagWithParent:
    def _flag(self) -> RulesengineFlag:
        return RulesengineFlag.model_validate(flag_data())

    def test_pooled_check_passes_where_the_child_alone_fails(self, engine: RulesEngineClient) -> None:
        own = RulesengineCompany.model_validate(child_data(2))
        the_parent = RulesengineCompany.model_validate(parent_data(100))

        assert engine.check_flag(self._flag(), own).value is False
        assert engine.check_flag(self._flag(), own, parent=the_parent).value is True

    def test_a_parent_with_nothing_to_spend_does_not_help(self, engine: RulesEngineClient) -> None:
        own = RulesengineCompany.model_validate(child_data(2))
        the_parent = RulesengineCompany.model_validate(parent_data(-30))

        assert engine.check_flag(self._flag(), own, parent=the_parent).value is False

    def test_the_parent_rides_in_the_envelope_only_when_given(self, engine: RulesEngineClient) -> None:
        captured: list[str] = []
        original = engine._call_wasm

        def spy(input_json: str) -> str:
            captured.append(input_json)
            return original(input_json)

        engine._call_wasm = spy  # type: ignore[method-assign]
        own = RulesengineCompany.model_validate(child_data(2))

        engine.check_flag(self._flag(), own)
        engine.check_flag(self._flag(), own, parent=RulesengineCompany.model_validate(parent_data(100)))

        assert "parent" not in json.loads(captured[0])
        assert json.loads(captured[1])["parent"]["id"] == PARENT_ID

    def test_a_mismatched_parent_fails_the_check(self, engine: RulesEngineClient) -> None:
        own = RulesengineCompany.model_validate(child_data(2))
        stranger = RulesengineCompany.model_validate(parent_data(100, "comp_stranger"))

        with pytest.raises(RuntimeError, match="checkFlagCombined"):
            engine.check_flag(self._flag(), own, parent=stranger)


@pytest.fixture
async def harness(engine: RulesEngineClient) -> Any:
    h = await Harness(engine=engine).start()
    yield h
    await h.close()


class TestDataStreamPooling:
    async def test_check_pools_parent_credits_once_the_parent_arrives(self, harness: Harness) -> None:
        await harness.push(full_message(child_data(2)))
        await harness.await_request(PARENT_KEYS)
        await harness.await_cached(CHILD_KEYS)
        own = await harness.client.get_company_without_parent(CHILD_KEYS)
        flag = await harness.client.get_flag(FLAG_KEY)
        assert flag is not None
        assert harness.client.evaluate_flag(flag, own, None).value is False

        await harness.push(full_message(parent_data(100)))
        await harness.await_cached(PARENT_KEYS)

        assert (await harness.check()).value is True

    async def test_check_pools_a_parent_holding_only_packs(self, harness: Harness) -> None:
        pack_parent = parent_data(100)
        pack_parent["subscription"] = {
            "id": "sub_parent",
            "period_start": "2026-12-01T00:00:00Z",
            "period_end": "2027-01-01T00:00:00Z",
        }

        await harness.push(full_message(child_data(2)))
        await harness.await_request(PARENT_KEYS)
        await harness.push(full_message(pack_parent))
        await harness.await_cached(PARENT_KEYS)

        assert (await harness.check()).value is True

    async def test_cached_child_keeps_its_own_credits_after_a_merged_evaluation(self, harness: Harness) -> None:
        await harness.push_child_and_parent(2, 100)

        assert (await harness.check()).value is True

        merged = await harness.client.get_company(CHILD_KEYS)
        assert balance(merged) == 102
        assert merged.entitlements and merged.entitlements[0].credit_remaining == 102
        stored = await harness.stored(CHILD_ID)
        assert balance(stored) == 2
        assert stored.entitlements and stored.entitlements[0].credit_remaining == 2

    async def test_parent_credit_partial_changes_the_childs_next_evaluation(self, harness: Harness) -> None:
        await harness.push_child_and_parent(2, 100)
        assert (await harness.check()).value is True

        await harness.push(partial_message(PARENT_ID, {"credit_balances": {CREDIT_ID: 1}}))

        assert (await harness.check()).value is False
        assert balance(await harness.client.get_company(CHILD_KEYS)) == 3

    async def test_full_child_message_moving_to_another_parent_pools_the_new_parent(self, harness: Harness) -> None:
        other = "comp_parent_2"
        await harness.push_child_and_parent(2, 100)
        assert (await harness.check()).value is True

        await harness.push(full_message(child_data(2, parent_id=other)))
        await harness.await_request({"id": other})
        await harness.push(full_message(parent_data(1, other)))
        await harness.await_cached({"id": other})

        assert (await harness.check()).value is False
        company = await harness.client.get_company(CHILD_KEYS)
        assert balance(company) == 3
        assert company.entitlements and company.entitlements[0].credit_remaining == 3

    async def test_full_child_message_dropping_its_parent_evaluates_own_credits(self, harness: Harness) -> None:
        await harness.push_child_and_parent(2, 100)
        assert (await harness.check()).value is True

        await harness.push(full_message(child_data(2, parent_id=None)))

        assert (await harness.check()).value is False
        company = await harness.client.get_company(CHILD_KEYS)
        assert getattr(company, "parent_id", None) is None
        assert balance(company) == 2


class TestReplicatorPooling:
    async def test_merges_a_cached_parent(self, engine: RulesEngineClient) -> None:
        client, _ = replicator_client(child_data(2), parent_data(100), engine=engine)
        keys = {"id": CHILD_ID}

        result = await client.check_flag(CheckFlagRequestBody(company=keys), FLAG_KEY)

        assert result.value is True
        assert balance(await client.get_cached_company(keys)) == 102
        assert balance(await client.get_company(keys)) == 102

    async def test_keeps_own_credits_without_a_cached_parent(self, engine: RulesEngineClient) -> None:
        client, _ = replicator_client(child_data(2), engine=engine)
        keys = {"id": CHILD_ID}

        result = await client.check_flag(CheckFlagRequestBody(company=keys), FLAG_KEY)

        assert result.value is False
        assert balance(await client.get_cached_company(keys)) == 2
