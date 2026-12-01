import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import main


class AdminAuthTests(unittest.TestCase):
    def call(self, authorization, token):
        with patch.object(main.settings, "admin_api_token", token):
            return main.require_admin(authorization=authorization)

    def test_unset_token_leaves_the_endpoint_open(self):
        self.assertIsNone(self.call(None, ""))

    def test_missing_or_wrong_token_is_rejected(self):
        with self.assertRaises(HTTPException) as missing:
            self.call(None, "s3cret")
        self.assertEqual(missing.exception.status_code, 401)
        with self.assertRaises(HTTPException):
            self.call("Bearer wrong", "s3cret")

    def test_correct_token_is_accepted(self):
        self.assertIsNone(self.call("Bearer s3cret", "s3cret"))
