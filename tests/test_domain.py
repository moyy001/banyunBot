import unittest
from datetime import UTC, datetime

from relay.domain import MessageBatch, SourceMessage


def message(message_id: int, grouped_id: int | None = None) -> SourceMessage:
    return SourceMessage(100, message_id, datetime.now(UTC), grouped_id=grouped_id)


class DomainTests(unittest.TestCase):
    def test_album_batch_orders_by_message_id(self) -> None:
        batch = MessageBatch(1, 100, [message(9, 77), message(7, 77), message(8, 77)])
        batch.ordered()
        self.assertEqual([item.message_id for item in batch.messages], [7, 8, 9])
        self.assertEqual(batch.grouped_id, 77)
        self.assertEqual(batch.first_message_id, 7)
        self.assertEqual(batch.last_message_id, 9)

    def test_mixed_group_has_no_grouped_id(self) -> None:
        batch = MessageBatch(1, 100, [message(7, 77), message(8, None)])
        self.assertIsNone(batch.grouped_id)
