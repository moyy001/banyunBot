import unittest
from datetime import UTC, datetime

from relay.batching import iter_history_batches
from relay.domain import SourceMessage


def make_message(message_id: int, grouped_id: int | None = None) -> SourceMessage:
    return SourceMessage(10, message_id, datetime.now(UTC), grouped_id=grouped_id)


class BatchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_history_groups_adjacent_album_members(self) -> None:
        async def stream():
            for item in [
                make_message(1),
                make_message(2, 90),
                make_message(3, 90),
                make_message(4),
            ]:
                yield item

        batches = [batch async for batch in iter_history_batches(7, stream())]
        self.assertEqual(
            [[item.message_id for item in batch.messages] for batch in batches],
            [[1], [2, 3], [4]],
        )
