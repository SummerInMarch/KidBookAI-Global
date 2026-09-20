import unittest

from backend.book.generate_book import (
    IncompleteImageGenerationError,
    _image_generation_stats,
    _require_complete_image_generation,
)


class ImageCompletionTest(unittest.TestCase):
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
