import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from core.datastore import AppDatabase, BookTask, Child


class ChildProfileSyncTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        handle.close()
        self.path = Path(handle.name)
        self.db = AppDatabase(f"sqlite:///{self.path.as_posix()}")
        self.db.init_db()
        self.user_id = self.db.ensure_user("web_custom", "shared-parent")

    def tearDown(self):
        self.db.engine.dispose()
        self.path.unlink(missing_ok=True)

    def test_history_backfill_is_idempotent_and_links_tasks(self):
        order_id = self.db.create_order(
            user_id=self.user_id,
            status="pending_payment",
            draft={
                "child_name": "小雨",
                "child_age": "6岁",
                "child_gender": "女",
                "child_hobbies": "画画",
            },
        )
        task_id = "legacy_web_child"
        self.db.create_book_task(
            task_id=task_id,
            user_id=self.user_id,
            child_id=None,
            order_id=order_id,
            source="web",
            page_count=12,
            api_choice="mock",
            input_data={"child_name": "小雨", "child_age": "6岁", "gender": "女"},
            status="done",
        )

        self.assertEqual(self.db.sync_children_from_history(self.user_id), 1)
        self.assertEqual(self.db.sync_children_from_history(self.user_id), 0)

        with self.db.session_scope() as session:
            children = session.scalars(select(Child).where(Child.user_id == self.user_id)).all()
            self.assertEqual(len(children), 1)
            child = children[0]
            self.assertEqual((child.name, child.age, child.gender), ("小雨", "6岁", "女"))
            self.assertEqual(session.scalar(select(BookTask).where(BookTask.task_id == task_id)).child_id, child.id)
        self.assertEqual(self.db.get_order(order_id)["draft"]["child_id"], child.id)

    def test_web_upsert_refreshes_one_logical_child(self):
        first_id = self.db.upsert_child(
            self.user_id, "小雨", "5岁", "女", {"hobbies": "画画"}
        )
        second_id = self.db.upsert_child(
            self.user_id, " 小雨 ", "6岁", "女", {"mood": "开心"}
        )
        self.assertEqual(first_id, second_id)
        child = self.db.get_child(first_id)
        self.assertEqual(child["age"], "6岁")
        self.assertEqual(child["profile"]["hobbies"], "画画")
        self.assertEqual(child["profile"]["mood"], "开心")


if __name__ == "__main__":
    unittest.main()
