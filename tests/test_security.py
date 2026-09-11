import unittest
from types import SimpleNamespace

from relay.security import AdminAuthorizer, Operation, redact_secret


class SecurityTests(unittest.TestCase):
    def test_admin_whitelist(self) -> None:
        authorizer = AdminAuthorizer(SimpleNamespace(admin_user_ids=frozenset({42})))
        self.assertTrue(authorizer.decide(42, Operation.CREATE_TASK).allowed)
        self.assertFalse(authorizer.decide(7, Operation.VIEW).allowed)

    def test_secret_redaction_never_echoes_value(self) -> None:
        self.assertEqual(redact_secret("very-secret-token"), "<configured>")
        self.assertNotIn("very-secret", redact_secret("very-secret-token", visible_suffix=3))
