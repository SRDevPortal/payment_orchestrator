from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from payment_orchestrator.api import webhooks
from payment_orchestrator import logic


class DeliveryTests(TestCase):
    def setUp(self):
        self.fake = MagicMock()
        self.fake.local.response = {}
        self.fake.request.get_data.return_value = '{"event":"payment.captured"}'
        self.fake.db.db_type = "mariadb"
        self.fake.db.exists.return_value = False
        self.event = self.fake.get_doc.return_value
        self.event.name = "TEST-EVENT"
        self.settings = MagicMock(store_full_webhook_payload=False, enable_duplicate_webhook_guard=True)
        self.trace = []
        self.acquired = True

        def sql(query, args=None):
            self.trace.append((query, args))
            return [(50 if query.startswith("SELECT @@") else int(self.acquired),)]

        self.fake.db.sql.side_effect = sql
        self.fake.db.commit.side_effect = lambda: self.trace.append(("commit", None))
        for name, value in (
            ("frappe", self.fake), ("get_settings", lambda: self.settings),
            ("verify_razorpay_webhook_signature", lambda *args: True),
            ("is_razorpay_webhook_enabled", lambda **kw: True),
            ("now_ts", lambda: "2026-12-29"), ("_dispatch_event", MagicMock()),
        ):
            mocked = patch.object(webhooks, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_success_commits_before_unlock_and_restores_timeout(self):
        webhooks._dispatch_event.return_value = {"payment_entry": "PE", "payment_intent": "PI"}
        self.assertTrue(webhooks.razorpay()["ok"])
        self.event.db_set.assert_called_once_with({
            "processing_status": "Processed", "payment_entry": "PE", "payment_intent": "PI",
        })
        self.assertEqual(self.fake.get_doc.call_args.args[0]["payload"], "{}")
        self.assertEqual(self.trace[-3][0], "commit")
        self.assertIn("RELEASE_LOCK", self.trace[-2][0])
        self.assertEqual(self.trace[-1], ("SET SESSION innodb_lock_wait_timeout=%s", (50,)))

    def test_completed_duplicate_never_dispatches(self):
        self.fake.db.exists.return_value = True
        self.assertTrue(webhooks.razorpay()["duplicate"])
        self.event.db_set.assert_called_once_with({"processing_status": "Duplicate"})
        webhooks._dispatch_event.assert_not_called()

    def test_busy_delivery_is_not_acknowledged_or_unlocked(self):
        self.acquired = False
        self.assertFalse(webhooks.razorpay()["ok"])
        self.assertEqual(self.fake.local.response["http_status_code"], 503)
        webhooks._dispatch_event.assert_not_called()
        self.assertFalse(any("RELEASE_LOCK" in q for q, _ in self.trace))
        self.assertEqual(self.fake.db.set_value.call_args.args[2]["processing_status"], "Failed")

    def test_row_timeout_records_failure_and_allows_redelivery(self):
        webhooks._dispatch_event.side_effect = [webhooks.QueryTimeoutError(), {"payment_entry": "PE"}]
        self.assertFalse(webhooks.razorpay()["ok"])
        self.assertEqual(self.fake.local.response["http_status_code"], 503)
        self.fake.db.rollback.assert_called()
        self.assertIn("RELEASE_LOCK", self.trace[-2][0])
        self.assertEqual(self.trace[-1][1], (50,))
        self.fake.local.response = {}
        self.assertEqual(webhooks.razorpay()["payment_entry"], "PE")

    def test_disabled_guard_skips_advisory_lock(self):
        self.settings.enable_duplicate_webhook_guard = False
        webhooks._dispatch_event.return_value = {"ignored": True, "reason": "unsupported"}
        self.assertTrue(webhooks.razorpay()["ignored"])
        self.assertFalse(any("GET_LOCK" in q for q, _ in self.trace))
        self.fake.db.exists.assert_not_called()


class PaymentWriteTests(TestCase):
    def test_capture_batches_fields_and_keeps_provider_details(self):
        fake = MagicMock()
        doc = fake.get_doc.return_value
        doc.name = "PI"
        doc.reference_doctype = "Sales Invoice"
        doc.amount_requested = 100
        doc.request_channel = "POS"
        doc.provider_payment_id = None
        doc.provider_terminal_id = "terminal"
        payment = {"id": "pay_test", "amount": 7500, "status": "captured",
                   "order_id": "order_test", "notes": {"payment_intent": "PI"}}
        settings = SimpleNamespace(auto_create_payment_entry_on_success=False, enable_auto_allocation=False)
        with (patch.object(logic, "frappe", fake), patch.object(logic, "get_settings", return_value=settings),
              patch.object(logic, "is_payment_intent_fully_paid", return_value=False),
              patch.object(logic, "refresh_intent_and_reference"), patch.object(logic, "_publish_payment_completion")):
            logic.process_provider_payment_success({"payload": {"payment": {"entity": payment}}})
        doc.db_set.assert_called_once()
        values = doc.db_set.call_args.args[0]
        self.assertEqual(values["amount_paid"], 75)
        self.assertEqual(values["amount_unallocated"], 75)
        self.assertEqual(values["provider_payment_id"], "pay_test")
        self.assertEqual(values["provider_order_id"], "order_test")
        self.assertEqual(values["provider_terminal_id"], "terminal")
        self.assertEqual(values["pos_request_status"], "captured")

    def test_refund_rechecks_latest_ids_under_lock(self):
        fake = MagicMock()
        fake.db.get_value.return_value = "PI"
        fake.get_doc.return_value.provider_refund_ids = '["refund_test"]'
        fake.parse_json.return_value = ["refund_test"]
        with patch.object(logic, "frappe", fake):
            self.assertTrue(logic.process_provider_refund("payment", "refund_test", 75)["duplicate"])
        fake.get_doc.assert_called_once_with("Payment Intent", "PI", for_update=True)
        fake.get_doc.return_value.db_set.assert_not_called()
