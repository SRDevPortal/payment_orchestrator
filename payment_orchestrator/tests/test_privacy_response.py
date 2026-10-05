from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from payment_orchestrator.api.common.privacy_response import project_payment_response
from payment_orchestrator.api.whatsapp import send_payment_request


class PaymentPrivacyResponseTests(TestCase):
    def project(self, kind, response, *, full=False, enabled=True):
        config = {"privacy_shield_desk_enabled": True} if enabled else {}
        with (
            patch.object(frappe, "conf", config),
            patch(
                "privacy_shield.policy.current_capabilities",
                return_value=SimpleNamespace(view_full=full),
            ),
        ):
            return project_payment_response(kind, response)

    def test_gate_off_preserves_existing_contract(self):
        response = {"mobile_no": "919876543210", "message": "Original"}
        self.assertIs(self.project("message_preview", response, enabled=False), response)

    def test_full_view_preserves_existing_contract(self):
        response = {"mobile_no": "919876543210", "message": "Original"}
        self.assertIs(self.project("message_preview", response, full=True), response)

    def test_restricted_message_preview_masks_number_and_hides_message(self):
        response = {
            "ok": True,
            "payment_intent": "PAY-1",
            "mobile_no": "919876543210",
            "display_name": "Patient 919876543210",
            "message": "Pay 100 at https://provider.test/private",
        }
        projected = self.project("message_preview", response)

        self.assertEqual(projected["mask_mobile"], "********3210")
        self.assertEqual(projected["message"], "Message preview is hidden by your privacy permissions.")
        self.assertTrue(projected["details_restricted"])
        self.assertNotIn("mobile_no", projected)
        self.assertNotIn("display_name", projected)
        self.assertNotIn("919876543210", str(projected))
        self.assertNotIn("provider.test", str(projected))

    def test_restricted_message_result_hides_provider_error(self):
        response = {
            "ok": False,
            "payment_intent": "PAY-1",
            "mobile_no": "919876543210",
            "message": "Recipient 919876543210 is invalid: provider secret",
            "delivery_status": "Failed",
        }
        projected = self.project("message_result", response)

        self.assertEqual(projected["delivery_status"], "Failed")
        self.assertEqual(projected["message"], "Payment message could not be sent. Please contact accounts.")
        self.assertNotIn("provider secret", str(projected))
        self.assertNotIn("919876543210", str(projected))

    def test_restricted_dashboard_keeps_financial_summary_and_drops_customer_data(self):
        response = {
            "has_history": True,
            "summary": {"total_requested": 100, "currency": "INR", "party_mobile": "919876543210"},
            "intents": [{
                "name": "PAY-1",
                "amount_requested": 100,
                "currency": "INR",
                "status": "Requested",
                "payment_status": "customer 919876543210 declined",
                "gateway": "Razorpay",
                "payment_mode": "Payment Link",
                "request_type": "Advance",
                "party_mobile": "919876543210",
                "provider_payload_snapshot": '{"contact":"919876543210"}',
                "payment_link_url": "https://provider.test/private",
            }],
        }
        projected = self.project("dashboard", response)

        self.assertEqual(projected["summary"], {"total_requested": 100, "currency": "INR"})
        self.assertEqual(projected["intents"][0]["payment_status"], "failed")
        self.assertEqual(projected["intents"][0]["amount_requested"], 100)
        self.assertNotIn("919876543210", str(projected))
        self.assertNotIn("provider.test", str(projected))

    def test_restricted_intent_returns_only_operational_state(self):
        response = {
            "name": "PAY-1",
            "status": "Requested",
            "payment_status": "failed for 919876543210",
            "pos_failure_reason": "Customer 919876543210 declined",
            "amount_paid": 0,
            "gateway": "Pine Labs",
            "payment_mode": "POS",
            "provider_link_id": "plink",
            "provider_qr_id": None,
            "provider_pos_request_id": "pos-request",
            "party_mobile": "919876543210",
            "last_whatsapp_recipient": "919876543210",
            "provider_payload_snapshot": '{"contact":"919876543210"}',
        }
        projected = self.project("intent", response)

        self.assertEqual(projected["pos_failure_reason"], "Payment failed. Please retry or contact accounts.")
        self.assertTrue(projected["has_provider_link"])
        self.assertTrue(projected["has_provider_pos_request"])
        self.assertNotIn("919876543210", str(projected))
        self.assertNotIn("provider_payload_snapshot", projected)

    def test_provider_responses_are_allowlisted(self):
        razorpay = self.project("razorpay", {
            "status": "paid",
            "customer": {"contact": "919876543210"},
            "short_url": "https://provider.test/private",
        })
        refund = self.project("refund", {
            "status": "processed",
            "amount": 5000,
            "notes": {"mobile": "919876543210"},
        })

        self.assertEqual(razorpay, {"status": "paid"})
        self.assertEqual(refund, {"status": "processed", "amount": 5000, "details_restricted": True})
        self.assertNotIn("919876543210", str((razorpay, refund)))

    def test_unknown_response_kind_fails_closed(self):
        with self.assertRaises(ValueError):
            self.project("new_provider_contract", {"mobile_no": "919876543210"})

    def test_whatsapp_send_endpoint_is_post_only(self):
        self.assertEqual(
            frappe.allowed_http_methods_for_whitelisted_func[send_payment_request],
            ["POST"],
        )