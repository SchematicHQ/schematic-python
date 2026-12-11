from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

from schematic.datastream.datastream_client import DataStreamClient, DataStreamClientOptions
from schematic.datastream.types import DataStreamResp, EntityType, MessageType
from schematic.types import (
    CheckFlagRequestBody,
    RulesengineCheckFlagResult,
    RulesengineCompany,
    RulesengineFlag,
)

CHILD_ID = "comp_child"
PARENT_ID = "comp_parent"
CREDIT_ID = "credit-pooled"
FLAG_KEY = "pooled-credit-flag"
CONSUMPTION_RATE = 5.0
CHILD_KEYS = {"company_id": "child"}
PARENT_KEYS = {"id": PARENT_ID}


def company_data(
    company_id: str,
    keys: Dict[str, str],
    balance: float,
    parent_id: Optional[str] = None,
) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "id": company_id,
        "account_id": "acc_1",
        "environment_id": "env_1",
        "keys": keys,
        "billing_product_ids": [],
        "credit_balances": {CREDIT_ID: balance},
        "entitlements": [
            {
                "credit_id": CREDIT_ID,
                "credit_remaining": balance,
                "feature_id": "feat_pooled",
                "feature_key": FLAG_KEY,
                "value_type": "credit",
            }
        ],
        "metrics": [],
        "plan_ids": [],
        "plan_version_ids": [],
        "rules": [],
        "traits": [],
    }
    if parent_id is not None:
        data["parent_id"] = parent_id
    return data


def child_data(balance: float = 2, parent_id: Optional[str] = PARENT_ID) -> Dict[str, Any]:
    return company_data(CHILD_ID, CHILD_KEYS, balance, parent_id)


def parent_data(balance: float = 100, company_id: str = PARENT_ID) -> Dict[str, Any]:
    return company_data(company_id, {"company_id": company_id.removeprefix("comp_")}, balance)


def full_message(data: Dict[str, Any]) -> DataStreamResp:
    return DataStreamResp(data=data, entity_type=EntityType.COMPANY.value, message_type=MessageType.FULL.value)


def partial_message(company_id: str, fields: Dict[str, Any]) -> DataStreamResp:
    return DataStreamResp(
        data=fields,
        entity_type=EntityType.COMPANY.value,
        message_type=MessageType.PARTIAL.value,
        entity_id=company_id,
    )


def flag_data() -> Dict[str, Any]:
    return {
        "id": "flag_pooled",
        "key": FLAG_KEY,
        "account_id": "acc_1",
        "environment_id": "env_1",
        "default_value": False,
        "rules": [
            {
                "id": "rule_pooled",
                "account_id": "acc_1",
                "environment_id": "env_1",
                "name": "Credits",
                "rule_type": "plan_entitlement",
                "priority": 0,
                "value": True,
                "conditions": [
                    {
                        "id": "cond_pooled",
                        "account_id": "acc_1",
                        "environment_id": "env_1",
                        "condition_type": "credit",
                        "operator": "lt",
                        "resource_ids": [],
                        "trait_value": "",
                        "metric_value": 0,
                        "credit_id": CREDIT_ID,
                        "consumption_rate": CONSUMPTION_RATE,
                    }
                ],
                "condition_groups": [],
            }
        ],
    }


def flag_message() -> DataStreamResp:
    return DataStreamResp(
        data=flag_data(),
        entity_type=EntityType.FLAG.value,
        message_type=MessageType.FULL.value,
    )


def balance(company: Optional[RulesengineCompany]) -> Optional[float]:
    return company.credit_balances.get(CREDIT_ID) if company is not None else None


class FakeEngine:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.merges: List[Dict[str, Any]] = []

    def is_initialized(self) -> bool:
        return True

    def get_version_key(self) -> str:
        return "1"

    def check_flag(self, flag: RulesengineFlag, company: Any, user: Any, options: Any = None, **kwargs: Any) -> Any:
        self.checks.append({"company": company, "kwargs": kwargs})
        return RulesengineCheckFlagResult(value=True, flag_key=flag.key, reason="fake")

    def merge_parent(self, company: RulesengineCompany, parent: RulesengineCompany) -> RulesengineCompany:
        self.merges.append({"company": company, "parent": parent})
        pooled = dict(company.credit_balances)
        for credit_id, amount in parent.credit_balances.items():
            pooled[credit_id] = pooled.get(credit_id, 0) + max(amount, 0)
        return company.model_copy(update={"credit_balances": pooled, "parent_id": None})

    @property
    def last_parent(self) -> Optional[RulesengineCompany]:
        return self.checks[-1]["kwargs"].get("parent")


class MockCache:
    def __init__(self) -> None:
        self.store: Dict[str, Any] = {}

    async def get(self, key: str) -> Optional[Any]:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        self.store[key] = value

    async def set_keep_ttl(self, key: str, value: Any) -> None:
        self.store[key] = value

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def delete_missing(self, keys_to_keep: List[str], *, scan_pattern: Optional[str] = None) -> None:
        for key in [k for k in self.store if k not in keys_to_keep]:
            del self.store[key]


async def eventually(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


class Harness:
    def __init__(
        self,
        answer: Optional[Callable[[Dict[str, str]], Optional[Dict[str, Any]]]] = None,
        engine: Optional[Any] = None,
    ) -> None:
        self.company_cache = MockCache()
        self.client = DataStreamClient(
            DataStreamClientOptions(
                api_key="test-key",
                base_url="https://api.schematichq.com",
                logger=logging.getLogger("test_parent_companies"),
                company_cache=self.company_cache,  # type: ignore[arg-type]
            )
        )
        self.engine = engine if engine is not None else FakeEngine()
        self.client._rules_engine = self.engine  # type: ignore[assignment]
        self.requests: List[Dict[str, str]] = []
        self._answer = answer

        async def send(request: Any) -> None:
            if request.data.entity_type != EntityType.COMPANY:
                return
            keys = dict(request.data.keys)
            self.requests.append(keys)
            reply = self._answer(keys) if self._answer is not None else None
            if reply is not None:
                asyncio.get_running_loop().call_soon(
                    lambda: asyncio.ensure_future(self.client._handle_message(full_message(reply)))
                )

        ws = MagicMock()
        ws.is_connected = MagicMock(return_value=True)
        ws.send_message = AsyncMock(side_effect=send)
        ws.close = AsyncMock()
        self.client._ws_client = ws

    async def start(self) -> "Harness":
        await self.client._handle_message(flag_message())
        return self

    async def push(self, message: DataStreamResp) -> None:
        await self.client._handle_message(message)

    async def await_request(self, keys: Dict[str, str]) -> None:
        await eventually(lambda: keys in self.requests)

    async def await_cached(self, keys: Dict[str, str]) -> None:
        async def cached() -> bool:
            return await self.client._get_company_from_cache(keys) is not None

        deadline = time.monotonic() + 2.0
        while not await cached():
            if time.monotonic() > deadline:
                raise AssertionError(f"company {keys} never cached")
            await asyncio.sleep(0.01)

    async def push_child_and_parent(self, child_balance: float = 2, parent_balance: float = 100) -> None:
        await self.push(full_message(child_data(child_balance)))
        await self.await_request(PARENT_KEYS)
        await self.push(full_message(parent_data(parent_balance)))
        await self.await_cached(PARENT_KEYS)

    async def check(self) -> RulesengineCheckFlagResult:
        return await self.client.check_flag(CheckFlagRequestBody(company=CHILD_KEYS), FLAG_KEY)

    async def stored(self, company_id: str) -> RulesengineCompany:
        stored = self.company_cache.store[self.client._resource_id_cache_key("company", company_id)]
        assert isinstance(stored, RulesengineCompany)
        return stored

    async def close(self) -> None:
        await self.client.close()


def replicator_client(*companies: Dict[str, Any], engine: Optional[Any] = None) -> tuple[DataStreamClient, Any]:
    company_cache = MockCache()
    lookup_cache = MockCache()
    flag_cache = MockCache()
    client = DataStreamClient(
        DataStreamClientOptions(
            api_key="test-key",
            logger=logging.getLogger("test_parent_companies"),
            replicator_mode=True,
            replicator_health_url=None,
            company_cache=company_cache,  # type: ignore[arg-type]
            company_lookup_cache=lookup_cache,  # type: ignore[arg-type]
            user_cache=MockCache(),  # type: ignore[arg-type]
            user_lookup_cache=MockCache(),  # type: ignore[arg-type]
            flag_cache=flag_cache,  # type: ignore[arg-type]
        )
    )
    engine = engine if engine is not None else FakeEngine()
    client._rules_engine = engine  # type: ignore[assignment]
    for data in companies:
        company_cache.store[client._resource_id_cache_key("company", data["id"])] = data
    flag_cache.store[client._flag_cache_key(FLAG_KEY)] = flag_data()
    return client, engine
