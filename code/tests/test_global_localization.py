import unittest

from backend.book.creation_contract import normalize_creation_story_fields
from backend.book.script_agent import ScriptAgent


class GlobalLocalizationTest(unittest.TestCase):
    def setUp(self):
        self.agent = ScriptAgent()

    def test_uk_language_pronouns_and_cultural_context_reach_prompt(self):
        prompt = self.agent._build_prompt(
            child_name="Avery",
            child_age="5-7",
            gender="",
            personality="curious",
            interests="gardening",
            favorite_animal="foxes",
            values="kindness",
            scene="",
            family_members="two mums",
            special_wish="",
            other_info="",
            recent_event="",
            mood="",
            upcoming="",
            character_pronouns="they-them",
            cultural_setting="the UK",
            topics_to_avoid="scary situations",
            style_prompt="",
            scene_count=12,
            chat_history=[],
            content_language="en-gb",
        )

        self.assertIn("natural UK English", prompt)
        self.assertIn("they/them", prompt)
        self.assertIn("the UK", prompt)
        self.assertIn("scary situations", prompt)
        self.assertNotIn("主角称呼规则：小男孩", prompt)

    def test_bilingual_prompt_keeps_languages_on_separate_lines(self):
        prompt = self.agent._build_prompt(
            child_name="Mia",
            child_age="3-4",
            gender="",
            personality="",
            interests="",
            favorite_animal="",
            values="",
            scene="",
            family_members="",
            special_wish="",
            content_language="bilingual",
        )

        self.assertIn("English paragraph first", prompt)
        self.assertIn("Chinese equivalent on the next line", prompt)

    def test_new_story_fields_are_retained_with_contract_limits(self):
        fields = normalize_creation_story_fields({
            "cultural_setting": "A" * 200,
            "topics_to_avoid": "B" * 400,
        })

        self.assertEqual(len(fields["cultural_setting"]), 160)
        self.assertEqual(len(fields["topics_to_avoid"]), 300)


if __name__ == "__main__":
    unittest.main()
