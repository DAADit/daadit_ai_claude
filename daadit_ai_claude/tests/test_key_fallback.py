# -*- coding: utf-8 -*-
"""Failover between ordered Anthropic keys; HTTP is always mocked."""
import json
from datetime import timedelta
from unittest.mock import patch

import requests

from odoo.exceptions import AccessError, UserError
from odoo.tests import common, tagged

from ..services import key_fallback
from ..services.claude_client import ClaudeClient


MAIN = "test-main-secret"
FIRST = "test-first-reserve-secret"
SECOND = "test-second-reserve-secret"
THIRD = "test-third-reserve-secret"
CREDIT = "Your credit balance is too low to access the Anthropic API."


class Response:
    def __init__(self, status=200, message="", error_type="invalid_request_error"):
        self.status_code = status
        if status < 400:
            self.data = {"content": [{"type": "text", "text": "ok"}]}
        else:
            self.data = {
                "type": "error",
                "error": {"type": error_type, "message": message},
            }
        self.text = json.dumps(self.data)

    def json(self):
        return self.data


@tagged("post_install", "-at_install")
class TestClaudeKeyFallback(common.TransactionCase):

    def setUp(self):
        super().setUp()
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("daadit_ai_claude.claude_key_enabled", "True")
        icp.set_param("daadit_ai_claude.claude_key", MAIN)
        icp.set_param("daadit_ai_claude.claude_base_url", "https://api.anthropic.com/v1")
        icp.set_param("daadit_ai_claude.cost_cap_notify_email", "keys-test@example.invalid")

        Key = self.env["daadit.ai.claude.key"]
        Key.with_context(active_test=False).search([("is_main", "=", False)]).unlink()
        self.main = self.env.ref("daadit_ai_claude.claude_main_key")
        self.main.write({
            "active": True, "sequence": 10, "owner_id": False,
            "cooldown_until": False, "last_error": False,
            "last_error_at": False, "last_used": False, "notified_on": False,
        })
        Users = self.env["res.users"].with_context(no_reset_password=True)
        self.nick = Users.create({
            "name": "Nick test", "login": "nick-key-test@example.invalid"})
        self.adrie = Users.create({
            "name": "Adrie test", "login": "adrie-key-test@example.invalid"})
        # Create out of order to verify that priority, not creation order, counts.
        self.second = Key.create({
            "name": "Adrie", "owner_id": self.adrie.id,
            "sequence": 30, "api_key": SECOND})
        self.first = Key.create({
            "name": "Nick persoonlijk", "owner_id": self.nick.id,
            "sequence": 20, "api_key": FIRST})
        self.inactive = Key.create({
            "name": "Inactief", "owner_id": self.nick.id,
            "sequence": 15, "api_key": THIRD, "active": False})

        self.responses = {MAIN: Response(), FIRST: Response(), SECOND: Response()}
        self.calls = []
        post = patch(
            "odoo.addons.daadit_ai_claude.services.claude_client.requests.post",
            side_effect=self._http)
        get = patch(
            "odoo.addons.daadit_ai_claude.services.claude_client.requests.get",
            side_effect=self._http)
        self.post = post.start()
        self.get = get.start()
        self.addCleanup(post.stop)
        self.addCleanup(get.stop)

    def _http(self, url, **kwargs):
        key = kwargs["headers"]["x-api-key"]
        self.calls.append((key, kwargs.get("data")))
        response = self.responses[key]
        if isinstance(response, Exception):
            raise response
        return response

    def _client(self):
        return ClaudeClient.from_env(self.env)

    def _ask(self):
        return self._client().create_message(
            "claude-test", [{"role": "user", "content": "Hallo"}])

    def _used(self):
        return [key for key, _data in self.calls]

    def _mails(self):
        return self.env["mail.mail"].sudo().search([
            ("email_to", "=", "keys-test@example.invalid")])

    def test_main_key_is_first_by_default(self):
        self._ask()
        self.assertEqual(self._used(), [MAIN])
        self.assertTrue(self.main.last_used)
        self.assertFalse(self._mails())

    def test_credit_error_tries_active_keys_in_order(self):
        self.responses[MAIN] = Response(400, CREDIT + " " + MAIN)
        self.responses[FIRST] = Response(401, "invalid x-api-key")
        with self.assertLogs(
                "odoo.addons.daadit_ai_claude.services", level="WARNING") as logs:
            result = self._ask()
        self.assertEqual(result["content"][0]["text"], "ok")
        self.assertEqual(self._used(), [MAIN, FIRST, SECOND])
        self.assertEqual(len({data for _key, data in self.calls}), 1)
        self.assertTrue(self.main.last_error)
        self.assertTrue(self.main.last_error_at)
        self.assertTrue(self.main.cooldown_until)
        self.assertTrue(self.first.cooldown_until)
        self.assertTrue(self.second.last_used)
        self.assertFalse(self.inactive.last_used)

        mails = self._mails()
        self.assertEqual(len(mails), 2)
        text = " ".join("%s %s" % (m.subject, m.body_html) for m in mails)
        self.assertIn("Adrie test", text)
        self.assertIn("Nick test", text)
        output = text + " ".join(logs.output)
        for secret in (MAIN, FIRST, SECOND, THIRD):
            self.assertNotIn(secret, output)

    def test_eligible_errors_switch(self):
        cases = [
            (401, "invalid x-api-key", "authentication_error"),
            (402, "payment problem", "billing_error"),
            (403, "forbidden", "permission_error"),
            (400, CREDIT, "invalid_request_error"),
            (400, "billing problem", "billing_error"),
            (400, "key not scoped to a workspace", "invalid_request_error"),
            (400, "API key is not scoped to a workspace", "invalid_request_error"),
            (400, "workspace access denied", "invalid_request_error"),
            (400, "invalid api key", "authentication_error"),
            (400, "permission denied for key", "permission_error"),
        ]
        for status, message, error_type in cases:
            with self.subTest(status=status, message=message):
                self.main.action_reset_cooldown()
                self.calls.clear()
                self.responses[MAIN] = Response(status, message, error_type)
                self._ask()
                self.assertEqual(self._used(), [MAIN, FIRST])

    def test_other_errors_do_not_switch(self):
        self.responses[MAIN] = Response(400, "messages: field required")
        with self.assertRaises(UserError):
            self._ask()
        self.assertEqual(self._used(), [MAIN])

        self.calls.clear()
        self.responses[MAIN] = Response(429, "rate limit " + CREDIT)
        with self.assertRaises(UserError):
            self._ask()
        self.assertEqual(self._used(), [MAIN])

        self.calls.clear()
        self.responses[MAIN] = Response(529, "overloaded")
        with self.assertRaises(RuntimeError):
            self._ask()
        self.assertEqual(self._used(), [MAIN])

        self.calls.clear()
        self.responses[MAIN] = requests.ConnectionError("connection failed")
        with self.assertRaises(RuntimeError):
            self._ask()
        self.assertEqual(self._used(), [MAIN])
        self.assertFalse(self.main.cooldown_until)
        self.assertFalse(self._mails())

    def test_cooldown_and_return_to_main(self):
        self.responses[MAIN] = Response(401, "invalid x-api-key")
        self._ask()
        self.calls.clear()
        self._ask()
        self.assertEqual(self._used(), [FIRST])

        later = key_fallback._now() + timedelta(minutes=31)
        self.calls.clear()
        self.responses[MAIN] = Response()
        with patch.object(key_fallback, "_now", return_value=later):
            self._ask()
        self.assertEqual(self._used(), [MAIN])
        self.assertFalse(self.main.cooldown_until)

    def test_notification_once_per_day_per_key(self):
        self.responses[MAIN] = Response(403, "forbidden")
        self._ask()
        self.main.action_reset_cooldown()
        self._ask()
        self.assertEqual(len(self._mails()), 1)

        self.first.action_reset_cooldown()
        self.responses[FIRST] = Response(401, "disabled")
        self._ask()
        self.assertEqual(len(self._mails()), 2)

        self.main.action_reset_cooldown()
        with patch.object(key_fallback, "_today", return_value="2099-01-01"):
            self._ask()
        self.assertEqual(len(self._mails()), 3)

    def test_all_keys_fail_each_is_tried_once(self):
        for key in (MAIN, FIRST, SECOND):
            self.responses[key] = Response(401, "invalid api key " + key)
        with self.assertRaises(UserError) as caught:
            self._ask()
        self.assertEqual(self._used(), [MAIN, FIRST, SECOND])
        for secret in (MAIN, FIRST, SECOND):
            self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(len(self._mails()), 3)

    def test_custom_priority(self):
        self.first.sequence = 1
        self._ask()
        self.assertEqual(self._used(), [FIRST])

    def test_get_models_also_fails_over(self):
        self.responses[MAIN] = Response(401, "invalid x-api-key")
        self._client()._get("/models")
        self.assertEqual(self._used(), [MAIN, FIRST])

    def test_without_reserve_keys_existing_error_remains(self):
        (self.first | self.second | self.inactive).unlink()
        self.responses[MAIN] = Response(400, CREDIT)
        with self.assertRaises(UserError):
            self._ask()
        self.assertEqual(self._used(), [MAIN])

    def test_stock_main_key_remains_supported(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("daadit_ai_claude.claude_key_enabled", False)
        icp.set_param("ai.anthropic_key", MAIN)
        self.responses[MAIN] = Response(401, "invalid x-api-key")
        self._ask()
        self.assertEqual(self._used(), [MAIN, FIRST])

    def test_only_system_administrators_can_read_keys(self):
        self.nick.write({
            "group_ids": [(6, 0, [self.env.ref("base.group_user").id])],
        })
        with self.assertRaises(AccessError):
            self.first.with_user(self.nick).read(["api_key"])
