import unittest

from backend.book.generate_book import (
    IncompleteImageGenerationError,
    _image_generation_stats,
    _require_complete_image_generation,
    _script_structure_issues,
)


class ImageCompletionTest(unittest.TestCase):
    def test_incomplete_script_is_rejected(self):
        script = """【场景1】
【标题1】Beginning
【画面1】A child opens a door.
【文字1】The story begins.
【场景2】
【标题2】Cut off
【画面2】The scene is unfinished.
【文字2】The woods were dark and tall and smelled"""
        issues = _script_structure_issues(script, 3)
        self.assertTrue(issues)
        self.assertIn("场景编号不完整", issues[0])

    def test_complete_script_passes_structure_check(self):
        script = "\n".join(
            f"【场景{i}】\n【标题{i}】Title {i}\n"
            f"【画面{i}】Scene {i}.\n【文字{i}】Text {i}."
            for i in range(1, 3)
        )
        self.assertEqual(_script_structure_issues(script, 2), [])

    def test_placeholder_image_prevents_book_completion(self):
        scenes = [
            {
                "scene_num": index,
                "local_image_path": f"page-{index:04d}.png",
                "is_placeholder": index == 12,
            }
            for index in range(1, 13)
        ]

        stats = _image_generation_stats([{"page_num": 1, "scenes": scenes}], 12)

        self.assertEqual(stats["image_success"], 11)
        self.assertEqual(stats["image_total"], 12)
        self.assertEqual(stats["image_result_total"], 12)
        self.assertEqual(stats["placeholder_count"], 1)
        self.assertFalse(stats["complete"])
        with self.assertRaisesRegex(IncompleteImageGenerationError, "成功 11/12"):
            _require_complete_image_generation(stats)

    def test_missing_image_result_prevents_book_completion(self):
        pages = [
            {"page_num": index, "local_image_path": f"page-{index:04d}.png"}
            for index in range(1, 12)
        ]

        stats = _image_generation_stats(pages, 12)

        self.assertEqual(stats["image_success"], 11)
        self.assertEqual(stats["image_result_total"], 11)
        self.assertFalse(stats["complete"])
        with self.assertRaisesRegex(IncompleteImageGenerationError, "返回结果 11/12"):
            _require_complete_image_generation(stats)

    def test_all_real_images_allow_book_completion(self):
        pages = [
            {"page_num": index, "local_image_path": f"page-{index:04d}.png"}
            for index in range(1, 13)
        ]

        stats = _image_generation_stats(pages, 12)

        self.assertTrue(stats["complete"])
        _require_complete_image_generation(stats)


if __name__ == "__main__":
    unittest.main()
