import tempfile
import unittest
from pathlib import Path

from MUSIC_QUEUE import MAX_QUEUE_PER_CHAT, MusicQueueStore, QueueFullError


def request(title: str) -> dict:
    return {
        "kind": "query",
        "query": title,
        "title": title,
        "duration": 120,
        "is_video": False,
        "requester": "test",
        "requester_id": 1,
    }


class MusicQueueStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "queue.sqlite3")
        self.queue = MusicQueueStore(self.db_path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_fifo_and_chat_isolation(self) -> None:
        self.queue.add(-1001, request("first"))
        self.queue.add(-1001, request("second"))
        self.queue.add(-1002, request("other group"))
        self.assertEqual(self.queue.pop_next(-1001)["title"], "first")
        self.assertEqual(self.queue.pop_next(-1001)["title"], "second")
        self.assertEqual(self.queue.pop_next(-1001), None)
        self.assertEqual(self.queue.peek(-1002)["title"], "other group")

    def test_front_insert_and_persistence(self) -> None:
        self.queue.add(-1001, request("second"))
        self.queue.add(-1001, request("first"), front=True)
        reopened = MusicQueueStore(self.db_path)
        self.assertEqual(
            [item["title"] for item in reopened.list(-1001)],
            ["first", "second"],
        )

    def test_clear_returns_removed_count(self) -> None:
        self.queue.add(-1001, request("one"))
        self.queue.add(-1001, request("two"))
        self.assertEqual(self.queue.clear(-1001), 2)
        self.assertEqual(self.queue.count(-1001), 0)

    def test_request_id_persists_for_prefetch_matching(self) -> None:
        item = request("prefetch candidate")
        item["_request_id"] = "request-123"
        self.queue.add(-1001, item)
        self.assertEqual(self.queue.peek(-1001)["_request_id"], "request-123")
        self.assertEqual(self.queue.pop_next(-1001)["_request_id"], "request-123")

    def test_repeat_mode_persists(self) -> None:
        self.queue.set_repeat_mode(-1001, "queue")
        reopened = MusicQueueStore(self.db_path)
        self.assertEqual(reopened.get_repeat_mode(-1001), "queue")
        with self.assertRaises(ValueError):
            self.queue.set_repeat_mode(-1001, "invalid")

    def test_queue_limit(self) -> None:
        for index in range(MAX_QUEUE_PER_CHAT):
            self.queue.add(-1001, request(str(index)))
        with self.assertRaises(QueueFullError):
            self.queue.add(-1001, request("overflow"))

    def test_discard_startup_retries_preserves_normal_queue_items(self) -> None:
        retry = request("failed")
        retry["_startup_retry"] = True
        self.queue.add(-1001, retry, front=True)
        self.queue.add(-1001, request("normal"))
        self.assertEqual(self.queue.discard_startup_retries(-1001), 1)
        self.assertEqual([item["title"] for item in self.queue.list(-1001)], ["normal"])

    def test_discard_legacy_head_telegram_only_removes_untraceable_head(self) -> None:
        legacy = request("old Telegram retry")
        legacy["kind"] = "telegram"
        legacy["file_id"] = "test-file-id"
        self.queue.add(-1001, legacy)
        self.queue.add(-1001, request("normal"))
        self.assertTrue(self.queue.discard_legacy_head_telegram(-1001))
        self.assertEqual([item["title"] for item in self.queue.list(-1001)], ["normal"])

    def test_legacy_head_with_message_id_is_preserved(self) -> None:
        current = request("traceable Telegram item")
        current["kind"] = "telegram"
        current["file_id"] = "test-file-id"
        current["message_id"] = 12345
        self.queue.add(-1001, current)
        self.assertFalse(self.queue.discard_legacy_head_telegram(-1001))
        self.assertEqual(self.queue.peek(-1001)["message_id"], 12345)

    def test_shuffle_preserves_items(self) -> None:
        titles = ["one", "two", "three", "four"]
        for title in titles:
            self.queue.add(-1001, request(title))
        self.assertEqual(self.queue.shuffle(-1001), len(titles))
        self.assertCountEqual(
            [item["title"] for item in self.queue.list(-1001)],
            titles,
        )


if __name__ == "__main__":
    unittest.main()
