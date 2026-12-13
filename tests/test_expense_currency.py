import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

import server


class ExpenseCurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.expense = {
            "id": 12,
            "description": "Dinner",
            "cost": "15.00",
            "currency_code": "EUR",
            "group_id": 34,
            "date": "2026-04-27T12:00:00Z",
            "details": "Original note",
        }
        self.errors = {}
        stack = ExitStack()
        self.addCleanup(stack.close)
        client = stack.enter_context(httpx.Client(transport=httpx.MockTransport(self.respond)))
        stack.enter_context(patch("server.httpx.post", client.post))
        stack.enter_context(patch("server._headers", return_value={}))
        stack.enter_context(patch.object(
            httpx.HTTPTransport, "handle_request", side_effect=AssertionError("Unexpected network request")
        ))

    def respond(self, request):
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        self.requests.append((request.method, str(request.url), form))
        if self.errors:
            return httpx.Response(200, json={"expenses": [], "errors": self.errors})
        for field in ("description", "cost", "currency_code", "date", "details"):
            if field in form:
                self.expense[field] = form[field]
        if "group_id" in form:
            self.expense["group_id"] = int(form["group_id"])
        return httpx.Response(200, json={"expenses": [self.expense], "errors": {}})

    def create(self, **kwargs):
        return json.loads(server.create_expense(
            "Dinner", "15.00", 34, 1,
            [{"user_id": 1, "owed_share": "7.50"}, {"user_id": 2, "owed_share": "7.50"}],
            "2026-04-27", "Test note", **kwargs,
        ))

    def test_create_defaults_to_usd_and_keeps_existing_fields_and_splits(self):
        expense = self.create()
        self.assertEqual(self.requests, [("POST", f"{server.BASE_URL}/create_expense", {
            "description": "Dinner", "cost": "15.00", "group_id": "34", "currency_code": "USD",
            "date": "2026-04-27T12:00:00Z", "details": "Test note",
            "users__0__user_id": "1", "users__0__paid_share": "15.00", "users__0__owed_share": "7.50",
            "users__1__user_id": "2", "users__1__paid_share": "0.00", "users__1__owed_share": "7.50",
        })])
        self.assertEqual(expense, {
            "id": 12, "description": "Dinner", "cost": "15.00", "currency_code": "USD",
            "group_id": 34, "date": "2026-04-27T12:00:00Z", "notes": "Test note",
        })

    def test_create_sends_and_returns_explicit_currency(self):
        for code in ("EUR", "JPY", "CHF"):
            with self.subTest(code=code):
                self.assertEqual(self.create(currency_code=code)["currency_code"], code)
                self.assertEqual(self.requests[-1][2]["currency_code"], code)

    def test_cost_only_update_omits_currency_and_returns_existing_currency(self):
        expense = json.loads(server.update_expense(12, cost="20.00"))
        self.assertEqual(self.requests, [
            ("POST", f"{server.BASE_URL}/update_expense/12", {"cost": "20.00"}),
        ])
        self.assertEqual(expense["cost"], "20.00")
        self.assertEqual(expense["currency_code"], "EUR")

    def test_update_currency_with_or_without_cost(self):
        for fields in ({}, {"cost": "20.00"}):
            with self.subTest(fields=fields):
                expense = json.loads(server.update_expense(12, currency_code="GBP", **fields))
                self.assertEqual(self.requests[-1][2], {"currency_code": "GBP", **fields})
                self.assertEqual(expense["currency_code"], "GBP")

    def test_update_existing_positional_arguments(self):
        expense = json.loads(server.update_expense(12, None, None, "2026-05-01", "New note"))
        self.assertEqual(self.requests[-1][2], {"date": "2026-05-01T12:00:00Z", "details": "New note"})
        self.assertEqual(expense["currency_code"], "EUR")
        self.assertEqual(expense["notes"], "New note")

    def test_rejects_malformed_codes_without_sending_requests(self):
        for code in ("", "EU", "EURO", "euR", "12A", "EÜR", " EUR", "EUR\n"):
            with self.subTest(code=code):
                with self.assertRaisesRegex(ValueError, "currency_code"):
                    self.create(currency_code=code)
                with self.assertRaisesRegex(ValueError, "currency_code"):
                    server.update_expense(12, currency_code=code)
        self.assertEqual(self.requests, [])

    def test_passes_through_splitwise_unsupported_currency_error(self):
        self.errors = {"currency_code": ["is not supported"]}
        self.assertEqual(self.create(currency_code="ZZZ"), {"error": self.errors})
        self.assertEqual(json.loads(server.update_expense(12, currency_code="ZZZ")), {"error": self.errors})

    async def test_mcp_exposes_optional_currency_and_dispatches_it(self):
        async with create_connected_server_and_client_session(server.mcp) as session:
            schemas = {tool.name: tool.inputSchema for tool in (await session.list_tools()).tools}
            for name in ("create_expense", "update_expense"):
                self.assertIn("currency_code", schemas[name]["properties"])
                self.assertNotIn("currency_code", schemas[name]["required"])

            create_args = {
                "description": "Dinner", "cost": "15.00", "group_id": 34, "paid_by_user_id": 1,
                "splits": [{"user_id": 1, "owed_share": "15.00"}],
            }
            for fields, code in (({}, "USD"), ({"currency_code": "EUR"}, "EUR")):
                result = await session.call_tool("create_expense", {**create_args, **fields})
                self.assertFalse(result.isError, result.content)
                self.assertEqual(self.requests[-1][2]["currency_code"], code)

            result = await session.call_tool("update_expense", {"expense_id": 12, "currency_code": "CHF"})
            self.assertFalse(result.isError, result.content)
            self.assertEqual(self.requests[-1][2], {"currency_code": "CHF"})
            result = await session.call_tool("update_expense", {"expense_id": 12, "cost": "20.00"})
            self.assertFalse(result.isError, result.content)
            self.assertEqual(self.requests[-1][2], {"cost": "20.00"})
            result = await session.call_tool("update_expense", {"expense_id": 12, "currency_code": "EU"})
            self.assertTrue(result.isError)
            self.assertEqual(len(self.requests), 4)
