import re
import unittest
from pathlib import Path


TEMPLATE_PATH = Path(__file__).parents[1] / "frontend" / "templates" / "index.html"


class LibraryTemplateTest(unittest.TestCase):
    def test_library_filter_handler_is_defined(self):
        template = TEMPLATE_PATH.read_text(encoding="utf-8")

        self.assertRegex(template, r"function\s+filterLibrary\s*\(")
        self.assertEqual(
            set(re.findall(r"data-filter=\"([^\"]+)\"", template)),
            {"read", "expired", "draft"},
        )


if __name__ == "__main__":
    unittest.main()
