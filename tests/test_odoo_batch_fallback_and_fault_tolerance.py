"""
Comprehensive failure and fault-tolerance unit tests for OdooClient batch processing.
Tests server crashes, gateway timeouts, per-row fallback isolation,
posting failures, payment failures, and draft recovery.
"""
import http.client
import os
import socket
import sys
import unittest
from unittest.mock import MagicMock, patch
import xmlrpc.client

os.environ.setdefault("ODOO_URL", "https://mock.odoo.local")
os.environ.setdefault("ODOO_DB", "mock_db")
os.environ.setdefault("ODOO_USERNAME", "mock_user")
os.environ.setdefault("ODOO_API_KEY", "mock_key")
os.environ.setdefault("ODOO_JOURNAL_ID", "1")
os.environ.setdefault("ODOO_SALES_ACCOUNT_ID", "2")
os.environ.setdefault("ODOO_TAX_ID", "3")
os.environ.setdefault("ODOO_WALKIN_PARTNER_ID", "4")

SHARE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skidata-odoo-share"
)
if SHARE_DIR not in sys.path:
    sys.path.insert(0, SHARE_DIR)

from odoo_client import OdooClient


class TestOdooBatchFaultTolerance(unittest.TestCase):
    def setUp(self):
        self.mock_common = MagicMock()
        self.mock_common.authenticate.return_value = 42
        self.mock_models = MagicMock()

    def _proxy_factory(self, url):
        return self.mock_common if "common" in url else self.mock_models

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_batch_create_fails_falls_back_to_1by1_isolates_bad_ticket(self, mock_proxy_cls):
        """
        Scenario: In a batch of 3 tickets, ticket_B has an invalid tax ID.
        Batch creation fails. The engine must immediately drop to 1-by-1 fallback.
        Result: ticket_A and ticket_C are successfully created, posted, and paid.
        ticket_B is safely isolated with its exact error.
        Zero good tickets are dropped.
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        # Sequence of execute_kw calls:
        # 1. get_existing_records_map -> none exist
        # 2. create_invoices_batch for [tkt_A, tkt_B, tkt_C] -> FAILS with validation error!
        # --- Fallback to 1-by-1 ---
        # 3. search for tkt_A -> none
        # 4. create tkt_A -> 101
        # 5. action_post tkt_A -> True
        # 6. register_payment wizard create -> 901
        # 7. action_create_payments -> True
        # --- Process tkt_B (bad ticket) ---
        # 8. search for tkt_B -> none
        # 9. create tkt_B -> FAILS with ValidationError!
        # --- Process tkt_C ---
        # 10. search for tkt_C -> none
        # 11. create tkt_C -> 103
        # 12. action_post tkt_C -> True
        # 13. register_payment wizard create -> 903
        # 14. action_create_payments -> True

        self.mock_models.execute_kw.side_effect = [
            [],  # 1. get_existing_records_map
            xmlrpc.client.Fault(1, "ValidationError: Invalid Tax ID on row 2"),  # 2. Batch create fails!
            [],  # 3. search tkt_A
            101,  # 4. create tkt_A
            True,  # 5. post tkt_A
            901,  # 6. wizard create
            True,  # 7. pay tkt_A
            [],  # 8. search tkt_B
            xmlrpc.client.Fault(1, "ValidationError: Invalid Tax ID on row 2"),  # 9. create tkt_B fails!
            [],  # 10. search tkt_C
            103,  # 11. create tkt_C
            True,  # 12. post tkt_C
            903,  # 13. wizard create
            True,  # 14. pay tkt_C
        ]

        client = OdooClient()
        payloads = [
            ("tkt_A", {"ticket_sequence": "tkt_A", "price_unit": 10}),
            ("tkt_B", {"ticket_sequence": "tkt_B", "price_unit": 20}),
            ("tkt_C", {"ticket_sequence": "tkt_C", "price_unit": 30}),
        ]

        results = client.process_batch(
            payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0, batch_size=50
        )

        # 2 good tickets created, posted and paid!
        self.assertEqual(len(results["created"]), 2)
        created_seqs = [r["ticket_sequence"] for r in results["created"]]
        self.assertEqual(created_seqs, ["tkt_A", "tkt_C"])
        self.assertTrue(results["created"][0]["posted"])
        self.assertTrue(results["created"][0]["paid"])
        self.assertTrue(results["created"][1]["posted"])
        self.assertTrue(results["created"][1]["paid"])

        # 1 bad ticket safely isolated!
        self.assertEqual(len(results["failed"]), 1)
        self.assertEqual(results["failed"][0]["ticket_sequence"], "tkt_B")
        self.assertIn("Invalid Tax ID", results["failed"][0]["error"])

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_batch_post_fails_falls_back_to_individual_posts(self, mock_proxy_cls):
        """
        Scenario: Batch create succeeds for 2 tickets [101, 102].
        Batch action_post fails due to a non-transient business validation error on one move.
        Engine must fall back to individual posts:
        Invoice 101 posts and pays successfully.
        Invoice 102 fails posting, does not pay, and records post_error.
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        self.mock_models.execute_kw.side_effect = [
            [],  # 1. search existing -> none
            [101, 102],  # 2. batch create -> [101, 102]
            xmlrpc.client.Fault(4, "UserError: Account closed on move 102"),  # 3. batch post fails (non-transient)!
            True,  # 4. individual post 101 succeeds!
            xmlrpc.client.Fault(4, "UserError: Account closed on move 102"),  # 5. individual post 102 fails
            901,  # 6. payment wizard create for 101
            True,  # 7. action_create_payments for 101
        ]

        client = OdooClient()
        payloads = [
            ("tkt_1", {"ticket_sequence": "tkt_1"}),
            ("tkt_2", {"ticket_sequence": "tkt_2"}),
        ]

        results = client.process_batch(payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0)

        self.assertEqual(len(results["created"]), 2)
        # Ticket 1 was posted and paid
        self.assertTrue(results["created"][0]["posted"])
        self.assertTrue(results["created"][0]["paid"])
        # Ticket 2 failed posting, so was not paid
        self.assertFalse(results["created"][1]["posted"])
        self.assertFalse(results["created"][1]["paid"])
        self.assertIn("Account closed", results["created"][1].get("post_error", ""))

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_payment_failure_isolation_does_not_halt_batch(self, mock_proxy_cls):
        """
        Scenario: Batch create and post succeed.
        Payment wizard succeeds on ticket 1, but fails on ticket 2 (e.g. journal closed).
        Ticket 1 gets paid=True. Ticket 2 records pay_error, but remains posted=True.
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        self.mock_models.execute_kw.side_effect = [
            [],  # 1. get_existing_records_map
            [201, 202],  # 2. Batch create succeeds
            True,  # 3. Batch post succeeds
            881,  # 4. wizard create for 201
            True,  # 5. action_create_payments 201
            xmlrpc.client.Fault(3, "AccountingPeriodClosed: Journal 99 is locked"),  # 6. wizard create for 202 fails!
        ]

        client = OdooClient()
        payloads = [
            ("tkt_P1", {"ticket_sequence": "tkt_P1"}),
            ("tkt_P2", {"ticket_sequence": "tkt_P2"}),
        ]

        results = client.process_batch(payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0)

        self.assertEqual(len(results["created"]), 2)
        self.assertTrue(results["created"][0]["paid"])
        self.assertFalse(results["created"][1]["paid"])
        self.assertTrue(results["created"][1]["posted"])
        self.assertIn("AccountingPeriodClosed", results["created"][1]["pay_error"])

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_transient_gateway_504_during_batch_create_retried_and_succeeds(self, mock_proxy_cls):
        """
        Scenario: Server drops connection with 504 Gateway Time-out on first batch create attempt.
        Engine retries automatically via _execute and succeeds on second attempt without falling back.
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        self.mock_models.execute_kw.side_effect = [
            [],  # 1. get_existing_records_map
            Exception("504 Gateway Time-out"),  # 2. Batch create transient error
            [301, 302],  # 3. Batch create retry succeeds!
            True,  # 4. Batch post succeeds
            771, True,  # 5-6. pay 301
            772, True,  # 7-8. pay 302
        ]

        client = OdooClient()
        payloads = [
            ("tkt_G1", {"ticket_sequence": "tkt_G1"}),
            ("tkt_G2", {"ticket_sequence": "tkt_G2"}),
        ]

        results = client.process_batch(payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0)

        self.assertEqual(len(results["created"]), 2)
        self.assertEqual(results["created"][0]["move_id"], 301)
        self.assertEqual(results["created"][1]["move_id"], 302)
        self.assertTrue(results["created"][0]["paid"])
        self.assertTrue(results["created"][1]["paid"])
        self.assertEqual(results["failed"], [])

        # Verify action_post_batch passed exact list of IDs [301, 302] without double-nesting
        post_calls = [
            c for c in self.mock_models.execute_kw.call_args_list if len(c[0]) > 4 and c[0][4] == "action_post"
        ]
        self.assertTrue(len(post_calls) >= 1)
        # 6th arg in execute_kw is the positional args list: should be [[301, 302]]
        self.assertEqual(post_calls[0][0][5], [[301, 302]])

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_draft_recovery_in_fallback_prevents_duplicate_creation(self, mock_proxy_cls):
        """
        Scenario: Batch create crashed after the Odoo database actually wrote draft move 401.
        In 1-by-1 fallback, search reveals draft move 401 already exists in Odoo!
        Engine must reuse move 401 and post/pay it, NEVER calling create again (0 duplicate).
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        self.mock_models.execute_kw.side_effect = [
            [],  # 1. initial get_existing_records_map
            ValueError("Client network disconnected before receiving batch response"),  # 2. Batch create fails!
            # --- Fallback 1-by-1 ---
            [401],  # 3. search("ticket_sequence = tkt_RECOVER") finds draft 401!
            # (Notice: create_invoice is SKIPPED!)
            True,  # 4. action_post 401
            661,  # 5. wizard create
            True,  # 6. action_create_payments
        ]

        client = OdooClient()
        payloads = [("tkt_RECOVER", {"ticket_sequence": "tkt_RECOVER"})]

        results = client.process_batch(payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0)

        self.assertEqual(len(results["created"]), 1)
        self.assertEqual(results["created"][0]["ticket_sequence"], "tkt_RECOVER")
        self.assertEqual(results["created"][0]["move_id"], 401)
        self.assertTrue(results["created"][0]["posted"])
        self.assertTrue(results["created"][0]["paid"])

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_batch_size_none_or_zero_defensively_sanitized(self, mock_proxy_cls):
        """
        Verify that passing batch_size=None or batch_size=0 does not crash with
        TypeError or ZeroDivisionError, but safely defaults to a positive integer.
        """
        mock_proxy_cls.side_effect = self._proxy_factory
        self.mock_models.execute_kw.side_effect = [
            [],  # get_existing_records_map
            [101],  # batch create
            True,  # batch post
            501, True,  # pay
            [],  # get_existing_records_map
            [102],  # batch create
            True,  # batch post
            502, True,  # pay
        ]

        client = OdooClient()
        p1 = [("tkt_NONE", {"ticket_sequence": "tkt_NONE"})]
        res1 = client.process_batch(p1, post=True, pay=True, payment_journal_id=99, pacing_delay=0, batch_size=None)
        self.assertEqual(len(res1["created"]), 1)

        p2 = [("tkt_ZERO", {"ticket_sequence": "tkt_ZERO"})]
        res2 = client.process_batch(p2, post=True, pay=True, payment_journal_id=99, pacing_delay=0, batch_size=0)
        self.assertEqual(len(res2["created"]), 1)

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_empty_payloads_list_returns_clean_results(self, mock_proxy_cls):
        """Verify that passing an empty payloads list returns safely without RPC calls."""
        mock_proxy_cls.side_effect = self._proxy_factory
        client = OdooClient()
        res = client.process_batch([])
        self.assertEqual(res, {"created": [], "skipped_duplicate": [], "failed": []})

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_missing_ticket_sequence_isolated_as_failed(self, mock_proxy_cls):
        """
        Payloads with blank or missing ticket_sequence must be isolated in results['failed']
        without halting valid tickets in the same run.
        """
        mock_proxy_cls.side_effect = self._proxy_factory
        self.mock_models.execute_kw.side_effect = [
            [],  # get_existing_records_map for valid ticket
            [201],  # batch create valid ticket
            True,  # batch post
        ]

        client = OdooClient()
        payloads = [
            ("", {"price_unit": 10}),  # missing ticket_sequence
            ("tkt_VALID", {"ticket_sequence": "tkt_VALID", "price_unit": 20}),
            ("tkt_BLANK", {"ticket_sequence": "   ", "price_unit": 30}),  # whitespace only
        ]

        res = client.process_batch(payloads, post=True, pay=False, pacing_delay=0)
        self.assertEqual(len(res["failed"]), 2)
        self.assertIn("Missing ticket_sequence", res["failed"][0]["error"])
        self.assertIn("Missing ticket_sequence", res["failed"][1]["error"])
        self.assertEqual(len(res["created"]), 1)
        self.assertEqual(res["created"][0]["ticket_sequence"], "tkt_VALID")

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_large_batch_multi_chunk_processing(self, mock_proxy_cls):
        """
        Verify that 125 tickets are split cleanly across 3 chunks of 50, 50, 25 (batch_size=50).
        All 125 invoices are created, posted, and paid.
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        chunk1_ids = list(range(1001, 1051))  # 50 IDs
        chunk2_ids = list(range(1051, 1101))  # 50 IDs
        chunk3_ids = list(range(1101, 1126))  # 25 IDs

        side_effects = [
            [],  # initial get_existing_records_map
            # Chunk 1:
            chunk1_ids,  # batch create 50
            True,  # batch post 50
        ]
        # Payments for chunk 1: 50 * (wizard_id, pay_result)
        for w_id in range(2001, 2051):
            side_effects.extend([w_id, True])

        # Chunk 2:
        side_effects.extend([
            chunk2_ids,  # batch create 50
            True,  # batch post 50
        ])
        # Payments for chunk 2:
        for w_id in range(2051, 2101):
            side_effects.extend([w_id, True])

        # Chunk 3:
        side_effects.extend([
            chunk3_ids,  # batch create 25
            True,  # batch post 25
        ])
        # Payments for chunk 3:
        for w_id in range(2101, 2126):
            side_effects.extend([w_id, True])

        self.mock_models.execute_kw.side_effect = side_effects

        client = OdooClient()
        payloads = [
            (f"TKT_{i:04d}", {"ticket_sequence": f"TKT_{i:04d}"})
            for i in range(1, 126)
        ]

        res = client.process_batch(
            payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0, batch_size=50
        )

        self.assertEqual(len(res["created"]), 125)
        self.assertEqual(len(res["skipped_duplicate"]), 0)
        self.assertEqual(len(res["failed"]), 0)
        self.assertTrue(all(r["posted"] and r["paid"] for r in res["created"]))

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_mixed_batch_dedup_healing_and_creation(self, mock_proxy_cls):
        """
        Verify that a mixed batch containing:
        1. Duplicate ticket (already posted & paid) -> skipped
        2. Draft ticket -> auto-healed (posted & paid)
        3. Unpaid posted ticket -> auto-healed (paid)
        4. Bad payload (empty sequence) -> failed
        5. Brand new tickets (2 tickets) -> batch created, posted, and paid
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        # get_existing_records_map returns records for tkt_DUP, tkt_DRAFT, tkt_UNPAID
        existing_records = [
            {"id": 301, "ticket_sequence": "tkt_DUP", "state": "posted", "payment_state": "paid"},
            {"id": 302, "ticket_sequence": "tkt_DRAFT", "state": "draft", "payment_state": "not_paid"},
            {"id": 303, "ticket_sequence": "tkt_UNPAID", "state": "posted", "payment_state": "not_paid"},
        ]

        self.mock_models.execute_kw.side_effect = [
            existing_records,  # 1. get_existing_records_map
            # Auto-heal tkt_DRAFT:
            True,  # 2. action_post 302
            801, True,  # 3-4. wizard create & pay 302
            # Auto-heal tkt_UNPAID:
            802, True,  # 5-6. wizard create & pay 303
            # Brand new batch (tkt_NEW1, tkt_NEW2):
            [401, 402],  # 7. batch create
            True,  # 8. batch post
            803, True,  # 9-10. pay 401
            804, True,  # 11-12. pay 402
        ]

        client = OdooClient()
        payloads = [
            ("tkt_DUP", {"ticket_sequence": "tkt_DUP"}),
            ("tkt_DRAFT", {"ticket_sequence": "tkt_DRAFT"}),
            ("tkt_UNPAID", {"ticket_sequence": "tkt_UNPAID"}),
            ("", {}),  # invalid
            ("tkt_NEW1", {"ticket_sequence": "tkt_NEW1"}),
            ("tkt_NEW2", {"ticket_sequence": "tkt_NEW2"}),
        ]

        res = client.process_batch(
            payloads, post=True, pay=True, payment_journal_id=99, pacing_delay=0, batch_size=50
        )

        self.assertEqual(len(res["skipped_duplicate"]), 1)
        self.assertEqual(res["skipped_duplicate"], ["tkt_DUP"])

        self.assertEqual(len(res["failed"]), 1)

        self.assertEqual(len(res["created"]), 4)
        healed_seqs = [r["ticket_sequence"] for r in res["created"] if r.get("healed")]
        new_seqs = [r["ticket_sequence"] for r in res["created"] if not r.get("healed")]
        self.assertEqual(healed_seqs, ["tkt_DRAFT", "tkt_UNPAID"])
        self.assertEqual(new_seqs, ["tkt_NEW1", "tkt_NEW2"])
        self.assertTrue(all(r["posted"] and r["paid"] for r in res["created"]))

    @patch("odoo_client.xmlrpc.client.ServerProxy")
    def test_batch_create_count_mismatch_triggers_safe_fallback(self, mock_proxy_cls):
        """
        If batch create unexpectedly returns fewer IDs than payloads (e.g. 1 ID for 2 payloads),
        the system must reject the batch and fall back to 1-by-1 per-row isolation
        to prevent ID-to-payload misattribution.
        """
        mock_proxy_cls.side_effect = self._proxy_factory

        self.mock_models.execute_kw.side_effect = [
            [],  # 1. get_existing_records_map
            [501],  # 2. batch create returns only 1 ID for 2 payloads (mismatch anomaly!)
            # --- Fallback 1-by-1 ---
            [],  # 3. search tkt_A -> none
            501,  # 4. create tkt_A -> 501
            True,  # 5. post tkt_A
            [],  # 6. search tkt_B -> none
            502,  # 7. create tkt_B -> 502
            True,  # 8. post tkt_B
        ]

        client = OdooClient()
        payloads = [
            ("tkt_A", {"ticket_sequence": "tkt_A"}),
            ("tkt_B", {"ticket_sequence": "tkt_B"}),
        ]

        res = client.process_batch(payloads, post=True, pay=False, pacing_delay=0)
        self.assertEqual(len(res["created"]), 2)
        self.assertEqual(res["created"][0]["move_id"], 501)
        self.assertEqual(res["created"][1]["move_id"], 502)


if __name__ == "__main__":
    unittest.main()
