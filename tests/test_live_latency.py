from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon import events
from telethon.tl.types import Message, PeerChannel

from relay.telegram_gateway import TelethonGateway


@pytest.mark.asyncio
@pytest.mark.parametrize("outgoing", [False, True])
async def test_source_post_from_reader_account_is_not_filtered_as_outgoing(outgoing):
    registered = {}

    class Client:
        def on(self, builder):
            def register(callback):
                registered.update(builder=builder, callback=callback)
                return callback

            return register

    gateway = object.__new__(TelethonGateway)
    gateway.client = Client()
    received = []

    async def consume(message):
        received.append(message)

    gateway.install_live_handler(consume)
    message = Message(
        id=42,
        peer_id=PeerChannel(123),
        date=datetime.now(UTC),
        message="latency regression",
        out=outgoing,
    )
    event = events.NewMessage.Event(message)
    registered["builder"].resolved = True
    assert registered["builder"].filter(event)
    await registered["callback"](event)
    assert len(received) == 1
    assert received[0].chat_id == -1000000000123
    assert received[0].message_id == 42


@pytest.mark.asyncio
async def test_target_only_event_does_not_create_source_relay():
    from relay.locks import LockRegistry
    from relay.supervisor import RelaySupervisor

    supervisor = RelaySupervisor(None, None, None, None, LockRegistry(), max_task_concurrency=1)
    # The broader event subscription still routes only explicitly configured sources.
    await supervisor.on_live_message(SimpleNamespace(chat_id=-1000000000456))
    assert not supervisor.runtimes
