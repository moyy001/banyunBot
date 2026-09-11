import unittest

from relay.domain import RuleKind
from relay.rules import InvalidRule, ReplacementRule, apply_replacements


class RuleTests(unittest.TestCase):
    def test_plain_replacement_is_case_insensitive_by_default(self) -> None:
        rules = [ReplacementRule(RuleKind.PLAIN, "Example.COM", "target.test")]
        self.assertEqual(
            apply_replacements("EXAMPLE.com / example.COM", rules),
            "target.test / target.test",
        )

    def test_rules_run_in_priority_order(self) -> None:
        rules = [
            ReplacementRule(RuleKind.PLAIN, "a", "b", priority=20),
            ReplacementRule(RuleKind.PLAIN, "b", "c", priority=10),
        ]
        self.assertEqual(apply_replacements("a", rules), "b")

    def test_regex_supports_capture_groups(self) -> None:
        rules = [ReplacementRule(RuleKind.REGEX, r"@(\w+)", r"user:\1")]
        self.assertEqual(apply_replacements("hello @Alice", rules), "hello user:Alice")

    def test_media_without_caption_stays_none(self) -> None:
        self.assertIsNone(apply_replacements(None, []))

    def test_invalid_regex_is_rejected(self) -> None:
        with self.assertRaises(InvalidRule):
            apply_replacements("text", [ReplacementRule(RuleKind.REGEX, "(", "")])
