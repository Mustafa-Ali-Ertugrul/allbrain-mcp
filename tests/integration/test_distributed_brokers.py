from __future__ import annotations

import asyncio
import os
import time
from urllib.parse import urlsplit

import pytest

from allbrain.domains.collaboration.agents.queue import QueueItem
from allbrain.domains.collaboration.agents.queues import RabbitMQTaskQueue, RedisQueueStore, RedisTaskQueue
from allbrain.domains.collaboration.workflow.models import TaskNode
from tests._helpers import service_url


def _redis_url() -> str:
    """These tests empty their database, so each parallel pytest worker gets its own."""
    worker = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:])
    return urlsplit(service_url("ALLBRAIN_TEST_REDIS_URL"))._replace(path=f"/{worker % 16}").geturl()


def _item(node_id: str) -> QueueItem:
    return QueueItem(
        node=TaskNode(node_id=node_id, task_id=f"task-{node_id}", goal="Broker contract"),
        agent_id="integration-agent",
        workflow_id="integration-workflow",
    )


@pytest.mark.asyncio
async def test_real_redis_round_trip_ack_and_reconnect() -> None:
    url = _redis_url()
    redis = pytest.importorskip("redis.asyncio")

    client = redis.from_url(url)
    await client.flushdb()
    producer = RedisTaskQueue(redis_url=url)
    await producer.enqueue(_item("redis"))
    await producer.close()

    consumer = RedisTaskQueue(redis_url=url)
    leased = await consumer.dequeue(timeout=1)
    assert leased is not None
    key = leased.metadata["idempotency_key"]
    await consumer.ack(leased)
    assert await client.hget(f"queue:{key}", "state") == b"completed"
    assert consumer.capabilities()["distributed_ready"] is False
    assert consumer.capabilities()["experimental"] is True
    await consumer.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_real_rabbitmq_round_trip_ack_and_reconnect() -> None:
    url = service_url("ALLBRAIN_TEST_AMQP_URL")
    pytest.importorskip("aio_pika")
    producer = RabbitMQTaskQueue(amqp_url=url, queue_name="allbrain.contract")
    queue = await producer._ensure_amqp()
    assert queue is not None, "RabbitMQ queue not available"
    await queue.purge()
    await producer.enqueue(_item("rabbit"))
    await producer.close()

    consumer = RabbitMQTaskQueue(amqp_url=url, queue_name="allbrain.contract")
    leased = await consumer.dequeue(timeout=1)
    assert leased is not None
    await consumer.ack(leased)
    started = time.monotonic()
    assert await consumer.dequeue(timeout=0.3) is None
    assert time.monotonic() - started >= 0.3
    assert await consumer.recover_expired() == 0
    with pytest.raises(NotImplementedError):
        consumer.empty()
    assert consumer.capabilities()["distributed_ready"] is False
    assert consumer.capabilities()["experimental"] is True
    await consumer.close()


@pytest.fixture(params=["simulation", "redis"])
async def make_queue(request: pytest.FixtureRequest):
    """Build queues that share one store; the real broker has to behave like the simulation."""
    shared: dict[str, object] = {"store": RedisQueueStore()}
    if request.param == "redis":
        url = _redis_url()
        redis = pytest.importorskip("redis.asyncio")
        async with redis.from_url(url) as client:
            await client.flushdb()
        shared = {"redis_url": url}
    queues: list[RedisTaskQueue] = []

    def build(**options) -> RedisTaskQueue:
        queues.append(RedisTaskQueue(**shared, **options))
        return queues[-1]

    yield build
    for queue in queues:
        await queue.close()


@pytest.mark.asyncio
async def test_queue_size_and_waiting(make_queue) -> None:
    queue = make_queue()
    assert queue.empty()
    assert await queue.recover_expired() == 0  # connects, so that the times below are only the waiting
    started = time.monotonic()
    assert await queue.dequeue() is None
    assert time.monotonic() - started < 0.2
    started = time.monotonic()
    assert await queue.dequeue(timeout=0.3) is None
    assert time.monotonic() - started >= 0.25  # Windows timers may fire one clock tick (about 16 ms) early
    for name in ("a", "b"):
        await queue.enqueue(_item(name))
    assert queue.qsize() == 2
    assert await queue.dequeue() is not None
    assert (queue.qsize(), queue.empty()) == (1, False)


@pytest.mark.asyncio
async def test_a_lost_worker_gives_its_item_back(make_queue) -> None:
    lost, other = make_queue(worker_id="lost", lease_ttl_seconds=0, max_attempts=2), make_queue(max_attempts=2)
    await lost.enqueue(_item("a"))
    await lost.enqueue(_item("b"))
    first = await lost.dequeue()
    assert first is not None
    again = await other.dequeue()
    assert again is not None
    assert (again.node.node_id, again.metadata["attempts"]) == ("a", 2)
    await other.nack(again)  # the second and last attempt
    following = await other.dequeue()
    assert following is not None and following.node.node_id == "b"
    assert other.empty()


@pytest.mark.asyncio
async def test_an_item_is_not_queued_twice(make_queue) -> None:
    queue = make_queue()
    await queue.enqueue(_item("a"))
    await queue.enqueue(_item("a"))
    leased = await queue.dequeue()
    assert leased is not None
    await queue.enqueue(_item("a"))
    await queue.renew_lease(leased)
    await queue.ack(leased)
    await queue.enqueue(_item("a"))
    assert queue.empty()


@pytest.mark.asyncio
async def test_a_rejected_item_is_not_handed_out_again(make_queue) -> None:
    queue = make_queue(lease_ttl_seconds=0)
    await queue.enqueue(_item("a"))
    leased = await queue.dequeue()
    assert leased is not None
    await queue.nack(leased, requeue=False)
    assert await queue.recover_expired() == 0
    assert await queue.dequeue() is None


@pytest.mark.asyncio
async def test_parallel_workers_never_share_an_item(make_queue) -> None:
    workers = [make_queue(worker_id=f"w{index}") for index in range(4)]
    for index in range(40):
        await workers[0].enqueue(_item(str(index)))
    leased = await asyncio.gather(*(worker.dequeue() for worker in workers for _ in range(10)))
    assert sorted(item.node.node_id for item in leased if item) == sorted(map(str, range(40)))


@pytest.mark.asyncio
async def test_a_late_worker_cannot_finish_a_reassigned_item(make_queue) -> None:
    late, current = make_queue(lease_ttl_seconds=0), make_queue()
    await late.enqueue(_item("a"))
    old = await late.dequeue()
    new = await current.dequeue()
    assert old is not None and new is not None
    await late.ack(old)
    await late.nack(old)
    await late.renew_lease(old)
    # Still leased to the current worker: neither free, nor finished, nor expired.
    assert await current.recover_expired() == 0
    assert current.empty()
    await current.nack(new)
    assert current.qsize() == 1


@pytest.mark.asyncio
async def test_an_entry_removed_from_redis_does_not_come_back() -> None:
    url = _redis_url()
    redis = pytest.importorskip("redis.asyncio")
    queue = RedisTaskQueue(redis_url=url, lease_ttl_seconds=0)
    async with redis.from_url(url) as client:
        await client.flushdb()
        await queue.enqueue(_item("a"))
        leased = await queue.dequeue()
        assert leased is not None
        await client.delete(f"queue:{leased.metadata['idempotency_key']}")
    assert await queue.recover_expired() == 0
    assert await queue.dequeue() is None
    await queue.close()


@pytest.mark.asyncio
async def test_a_text_mode_connection_works() -> None:
    queue = RedisTaskQueue(redis_url=f"{_redis_url()}?decode_responses=true")
    async with pytest.importorskip("redis.asyncio").from_url(_redis_url()) as client:
        await client.flushdb()
    await queue.enqueue(_item("a"))
    leased = await queue.dequeue()
    assert leased is not None and leased.node.node_id == "a"
    await queue.close()
