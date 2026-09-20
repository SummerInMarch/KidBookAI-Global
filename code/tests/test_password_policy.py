import unittest

from backend.user.password_policy import password_meets_policy


class PasswordPolicyTest(unittest.TestCase):
    def test_accepts_passwords_with_two_character_categories(self):
        for password in ("MemoTale1", "MemoTale!", "1234567!", "A1!memoX"):
            with self.subTest(password=password):
                self.assertTrue(password_meets_policy(password))

    def test_rejects_single_category_and_out_of_range_passwords(self):
        for password in ("onlyletters", "12345678", "!!!!!!!!", "Ab1!", "A1!" + "x" * 18):
            with self.subTest(password=password):
                self.assertFalse(password_meets_policy(password))
