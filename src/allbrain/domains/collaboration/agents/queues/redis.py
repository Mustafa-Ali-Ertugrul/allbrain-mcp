from __future__ import annotations

import asyncio
import copy
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from uuid6 import uuid7

from allbrain.domains.collaboration.agents.queue import QueueItem, TaskQueue
from allbrain.domains.governance.reliability.idempotency import IdempotencyKeyBuilder

# Optional real Redis client
try:
    import redis
    import redis.asyncio as aioredis

    HAS_REDIS = True
except ImportError:
    redis = None  # type: ignore[assignment]
    aioredis = None  # type: ignore[assignment]
    HAS_REDIS = False

# "queue:order" lists the queued keys, "queue:leased" the leased ones by expiry time. Each script runs
# as one step, so two workers never get the same item and a crash cannot lose one in between.
_NOW = "local t = redis.call('TIME') local now = t[1] + t[2] / 1000000 "
_CLEAR = "redis.call('HDEL', item, 'lease_id', 'leased_by', 'lease_expires_at') "
_ENQUEUE = """
local item = 'queue:' .. ARGV[1]
local state = redis.call('HGET', item, 'state')
if state == 'queued' or state == 'leased' or state == 'completed' then return 0 end
redis.call('HSET', item, 'state', 'queued', 'payload', ARGV[2], 'attempts', 0)
redis.call('RPUSH', 'queue:order', ARGV[1])
return 1
"""
_CLAIM = (
    _NOW
    + """
while true do
  local key = redis.call('LPOP', 'queue:order')
  if not key then return false end
  local item = 'queue:' .. key
  if redis.call('HGET', item, 'state') == 'queued' then
    redis.call('HSET', item, 'state', 'leased', 'lease_id', ARGV[1], 'leased_by', ARGV[2], 'lease_expires_at', ARGV[3])
    redis.call('ZADD', 'queue:leased', now + ARGV[4], key)
    return {redis.call('HGET', item, 'payload'), redis.call('HINCRBY', item, 'attempts', 1)}
  end
end
"""
)
_SETTLE = (
    """
local item = 'queue:' .. ARGV[1]
if redis.call('HGET', item, 'lease_id') ~= ARGV[2] then return 0 end
local state = ARGV[3]
if state == 'queued' and tonumber(redis.call('HGET', item, 'attempts') or 0) >= tonumber(ARGV[4]) then
  state = 'failed'
end
redis.call('ZREM', 'queue:leased', ARGV[1])
"""
    + _CLEAR
    + """
redis.call('HSET', item, 'state', state)
if state == 'queued' then redis.call('LPUSH', 'queue:order', ARGV[1]) end
return 1
"""
)
_RENEW = (
    _NOW
    + """
local item = 'queue:' .. ARGV[1]
if redis.call('HGET', item, 'lease_id') ~= ARGV[2] then return 0 end
redis.call('HSET', item, 'lease_expires_at', ARGV[3])
redis.call('ZADD', 'queue:leased', now + ARGV[4], ARGV[1])
return 1
"""
)
_RECOVER = (
    _NOW
    + """
local recovered = 0
for _, key in ipairs(redis.call('ZREVRANGEBYSCORE', 'queue:leased', now, '-inf')) do
  local item = 'queue:' .. key
  redis.call('ZREM', 'queue:leased', key)
"""
    + _CLEAR
    + """
  if redis.call('HGET', item, 'state') ~= 'leased' then
    -- removed from outside, nothing to give back
  elseif tonumber(redis.call('HGET', item, 'attempts') or 0) < tonumber(ARGV[1]) then
    redis.call('HSET', item, 'state', 'queued')
    redis.call('LPUSH', 'queue:order', key)
    recovered = recovered + 1
  else
    redis.call('HSET', item, 'state', 'failed')
  end
end
return recovered
"""
)


@dataclass
class _StoredItem:
    item: QueueItem
    state: str = "queued"
    attempts: int = 0
    lease_id: str | None = None
    leased_by: str | None = None
    lease_expires_at: datetime | None = None


@dataclass
class RedisQueueStore:
    records: dict[str, _StoredItem] = field(default_factory=dict)
    order: deque[str] = field(default_factory=deque)


class RedisTaskQueue(TaskQueue):
    """Lease-aware Redis queue adapter.

    When a `redis_url` is supplied and the `redis` package is installed
    (`pip install allbrain-agent-runtime[distributed]`), this adapter connects to a real
    Redis instance.  Otherwise it falls back to an in-memory simulation so that
    offline / chaos tests work without a broker.
    """

    def __init__(
        self,
        *,
        worker_id: str = "redis-worker",
        lease_ttl_seconds: int = 60,
        max_attempts: int = 3,
        store: RedisQueueStore | None = None,
        redis_url: str | None = None,
    ) -> None:
        self.worker_id = worker_id
        self.lease_ttl_seconds = lease_ttl_seconds
        self.max_attempts = max_attempts
        self._key_builder = IdempotencyKeyBuilder()
        self._redis_url = redis_url
        self._redis_client: aioredis.Redis | None = None  # type: ignore[arg-type]

        # Use real Redis when possible, otherwise fall back to local simulation.
        if redis_url and HAS_REDIS:
            self._use_real = True
            self.store: RedisQueueStore | None = None
        else:
            self._use_real = False
            self.store = store or RedisQueueStore()

    async def _get_redis(self) -> aioredis.Redis | None:  # type: ignore[valid-type]
        if self._redis_client is None and self._redis_url and HAS_REDIS:
            self._redis_client = await aioredis.from_url(self._redis_url)  # type: ignore[union-attr]
        return self._redis_client

    async def _run(self, script: str, *args: str | int) -> Any:
        client = await self._get_redis()
        return await client.eval(script, 0, *args)  # type: ignore[union-attr]

    def _lease_expiry(self) -> datetime:
        return _now() + timedelta(seconds=self.lease_ttl_seconds)

    async def enqueue(self, item: QueueItem) -> None:
        if self._use_real:
            key = str(item.metadata.get("idempotency_key") or self._key_builder.queue_item_key(item))
            item.metadata["idempotency_key"] = key
            await self._run(_ENQUEUE, key, item.model_dump_json())
            return
        # Fallback to local simulation
        key = str(item.metadata.get("idempotency_key") or self._key_builder.queue_item_key(item))
        existing = self.store.records.get(key)
        if existing and existing.state in {"queued", "leased", "completed"}:
            return
        item.metadata["idempotency_key"] = key
        self.store.records[key] = _StoredItem(item=item)
        self.store.order.append(key)

    async def dequeue(self, timeout: float | None = None) -> QueueItem | None:
        deadline = None if timeout is None else _now() + timedelta(seconds=timeout)
        while True:
            await self.recover_expired()
            item = await self._claim_real() if self._use_real else self._dequeue_once()
            if item is not None or timeout is None:
                return item
            if deadline and _now() >= deadline:
                return None
            await asyncio.sleep(0.05)

    async def _claim_real(self) -> QueueItem | None:
        lease_id = str(uuid7())
        expires_at = self._lease_expiry().isoformat()
        claimed = await self._run(_CLAIM, lease_id, self.worker_id, expires_at, self.lease_ttl_seconds)
        if not claimed:
            return None
        payload, attempts = claimed
        item = QueueItem.model_validate_json(payload)
        item.metadata.update({"lease_id": lease_id, "attempts": attempts})
        return item

    async def _settle_real(self, item: QueueItem, state: str) -> None:
        await self._run(_SETTLE, _key(item), str(item.metadata.get("lease_id")), state, self.max_attempts)

    def _dequeue_once(self) -> QueueItem | None:
        for key in list(self.store.order):
            record = self.store.records[key]
            if record.state != "queued" or record.attempts >= self.max_attempts:
                continue
            record.state = "leased"
            record.attempts += 1
            record.lease_id = str(uuid7())
            record.leased_by = self.worker_id
            record.lease_expires_at = self._lease_expiry()
            record.item.metadata.update(
                {"idempotency_key": key, "lease_id": record.lease_id, "attempts": record.attempts}
            )
            return copy.deepcopy(record.item)  # a later lease must not change this worker's copy
        return None

    def _held(self, item: QueueItem) -> _StoredItem | None:
        """The stored entry, if the caller's lease on it is still the current one."""
        record = self.store.records.get(_key(item))
        held = record and record.state == "leased" and record.lease_id == item.metadata.get("lease_id")
        return record if held else None

    async def ack(self, item: QueueItem) -> None:
        if self._use_real:
            await self._settle_real(item, "completed")
            return
        record = self._held(item)
        if record:
            record.state = "completed"

    async def nack(self, item: QueueItem, *, requeue: bool = True, reason: str | None = None) -> None:
        if self._use_real:
            await self._settle_real(item, "queued" if requeue else "failed")
            return
        record = self._held(item)
        if not record:
            return
        record.lease_id = None
        record.leased_by = None
        record.lease_expires_at = None
        record.state = "queued" if requeue and record.attempts < self.max_attempts else "failed"

    async def renew_lease(self, item: QueueItem) -> None:
        if self._use_real:
            lease_id = str(item.metadata.get("lease_id"))
            await self._run(_RENEW, _key(item), lease_id, self._lease_expiry().isoformat(), self.lease_ttl_seconds)
            return
        record = self._held(item)
        if record:
            record.lease_expires_at = self._lease_expiry()

    async def recover_expired(self) -> int:
        if self._use_real:
            return await self._run(_RECOVER, self.max_attempts)
        recovered = 0
        now = _now()
        for record in self.store.records.values():
            if record.state == "leased" and record.lease_expires_at and record.lease_expires_at <= now:
                record.state = "queued" if record.attempts < self.max_attempts else "failed"
                record.lease_id = None
                record.leased_by = None
                record.lease_expires_at = None
                if record.state == "queued":
                    recovered += 1
        return recovered

    def qsize(self) -> int:
        if self._use_real:
            with redis.Redis.from_url(self._redis_url) as client:
                return client.llen("queue:order")
        return sum(1 for record in self.store.records.values() if record.state == "queued")

    def empty(self) -> bool:
        return self.qsize() == 0

    def capabilities(self) -> dict[str, object]:
        cap: dict[str, object] = {"backend": "redis", "persistent": True, "lease_aware": True, "available": True}
        if self._use_real:
            cap["distributed_ready"] = False
            cap["experimental"] = True
        else:
            cap["distributed_ready"] = False
            cap["simulation"] = True
        return cap

    async def close(self) -> None:
        if self._redis_client is not None:
            await self._redis_client.aclose()
            self._redis_client = None


def _key(item: QueueItem) -> str:
    return str(item.metadata["idempotency_key"])


def _now() -> datetime:
    return datetime.now(UTC)
