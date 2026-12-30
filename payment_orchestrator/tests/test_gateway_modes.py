from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from payment_orchestrator.provider.pinelabs.payment_link import PineLabsPaymentLinkAdapter
from payment_orchestrator.provider.pinelabs.online import format_online_api_error
from payment_orchestrator.provider.razorpay.client import RazorpayClient
from payment_orchestrator.provider.razorpay.qr_code import RazorpayQRCodeAdapter, resolve_qr_image_url
from payment_orchestrator.api.common.validation import (
    has_payment_action_permission,
    payment_action_role_profiles,
    payment_action_roles,
    validate_patient_encounter_request,
)
from payment_orchestrator.api.pinelabs import pinelabs_amount, resolve_pos_request_type
from payment_orchestrator.api.razorpay import refund_payment
from payment_orchestrator.api.dashboard import _get_reference_dashboard, _get_reference_intents
from payment_orchestrator.logic import (
    _extract_payment_entity,
    _resolve_paid_to_account,
    _resolve_mode_of_payment,
    process_provider_payment_success,
    update_encounter_status_after_payment,
)
from payment_orchestrator.api.webhooks import _mark_refunded, razorpay as razorpay_webhook
from payment_orchestrator.api.whatsapp import ensure_whatsapp_supported_payment_intent
from payment_orchestrator.notifications.whatsapp import (
    build_payment_template_payload,
    build_payment_whatsapp_message,
    find_approved_whatsapp_template,
    is_template_fallback_error,
    normalize_mobile,
    payment_whatsapp_delivery_audit_values,
    payment_instruction,
    payment_template_body_preview,
    payment_template_name_for_intent,
    payment_whatsapp_audit_values,
    payment_whatsapp_transport,
    resolve_approved_payment_template,
    resolve_payment_channel_account,
)
from payment_orchestrator.payment_orchestrator.doctype.payment_orchestrator_settings.payment_orchestrator_settings import (
    PINELABS_BASE_URL,
    PINELABS_PAYMENT_LINK_DEFAULT_DISPLAY,
    PINELABS_ONLINE_BASE_URL,
    RAZORPAY_API_BASE_URL,
    PaymentOrchestratorSettings,
)
from payment_orchestrator.utils import (
    ensure_mode_of_payment,
    get_provider_mode_for_gateway_mode,
    is_gateway_enabled,
    is_gateway_mode_enabled,
    is_pinelabs_payment_link_enabled,
    is_pinelabs_pos_enabled,
    is_razorpay_payment_link_enabled,
)


class PatientEncounterPaymentValidationTests(TestCase):
    @staticmethod
    def _doc(encounter_type, docstatus=0):
        return SimpleNamespace(
            sr_encounter_type=encounter_type,
            docstatus=docstatus,
        )

    def test_draft_order_encounter_is_allowed(self):
        validate_patient_encounter_request(self._doc("Order"))

    def test_draft_appointment_encounter_is_allowed(self):
        validate_patient_encounter_request(self._doc("Appointment"))

    def test_unsupported_encounter_type_is_rejected(self):
        with self.assertRaisesRegex(
            Exception,
            "only for Order or Appointment Patient Encounters",
        ):
            validate_patient_encounter_request(self._doc("Followup"))

    def test_missing_encounter_type_is_rejected(self):
        with self.assertRaisesRegex(
            Exception,
            "only for Order or Appointment Patient Encounters",
        ):
            validate_patient_encounter_request(self._doc(None))

    def test_submitted_supported_encounter_is_rejected(self):
        with self.assertRaisesRegex(Exception, "only for a draft Patient Encounter"):
            validate_patient_encounter_request(self._doc("Appointment", docstatus=1))


class ResetInactiveGatewayFieldsTests(TestCase):
    def _settings(self, **overrides):
        class Settings(SimpleNamespace):
            def clear_secret(self, fieldname):
                self.cleared_secrets.append(fieldname)

        defaults = {
            "cleared_secrets": [],
            "enable_razorpay": 1,
            "enable_razorpay_payment_link": 1,
            "enable_razorpay_qr_code": 1,
            "enable_razorpay_pos": 1,
            "enable_razorpay_webhook_processing": 1,
            "razorpay_payment_link_mode": "Live",
            "razorpay_qr_code_mode": "Live",
            "razorpay_pos_mode": "Live",
            "key_id": "legacy_rzp_key",
            "razorpay_test_key_id": "rzp_test_key",
            "razorpay_live_key_id": "rzp_live_key",
            "api_base_url": "https://custom.razorpay.example/v1",
            "enable_pinelabs": 1,
            "enable_pinelabs_payment_link": 1,
            "enable_pinelabs_pos": 1,
            "enable_pinelabs_postback_processing": 1,
            "pinelabs_payment_link_mode": "Live",
            "pinelabs_payment_link_after_payment_display": "Payment Orchestrator Page",
            "pinelabs_online_client_id": "online-client",
            "pinelabs_online_base_url": "https://custom-pinelabs.example",
            "pinelabs_payment_link_callback_url": "https://example.com/success",
            "pinelabs_payment_link_failure_callback_url": "https://example.com/fail",
            "pinelabs_pos_mode": "Live",
            "pinelabs_merchant_id": "merchant",
            "pinelabs_store_id": "store",
            "pinelabs_client_id": "client",
            "pinelabs_user_id": "user",
            "pinelabs_allowed_payment_mode": "1",
            "pinelabs_auto_cancel_duration": 10,
            "pinelabs_base_url": "https://custom-pos.example",
            "default_pos_device_id": "device",
            "pos_timeout_seconds": 45,
            "pos_mode_of_payment": "Custom POS",
        }
        defaults.update(overrides)
        return Settings(**defaults)

    def test_disabled_razorpay_resets_all_razorpay_fields(self):
        settings = self._settings(enable_razorpay=0)

        PaymentOrchestratorSettings.reset_inactive_razorpay_fields(settings)

        self.assertEqual(settings.enable_razorpay_payment_link, 0)
        self.assertEqual(settings.enable_razorpay_qr_code, 0)
        self.assertEqual(settings.enable_razorpay_pos, 0)
        self.assertEqual(settings.enable_razorpay_webhook_processing, 0)
        self.assertEqual(settings.razorpay_payment_link_mode, "Test")
        self.assertEqual(settings.razorpay_qr_code_mode, "Test")
        self.assertEqual(settings.razorpay_pos_mode, "Test")
        self.assertIsNone(settings.razorpay_test_key_id)
        self.assertIsNone(settings.razorpay_live_key_id)
        self.assertEqual(settings.api_base_url, RAZORPAY_API_BASE_URL)
        self.assertEqual(settings.cleared_secrets, ["razorpay_test_key_secret", "razorpay_live_key_secret", "webhook_secret"])

    def test_pinelabs_resets_only_disabled_mode_fields(self):
        settings = self._settings(enable_pinelabs_payment_link=0, enable_pinelabs_pos=1)

        PaymentOrchestratorSettings.reset_inactive_pinelabs_fields(settings)

        self.assertEqual(settings.pinelabs_payment_link_mode, "Test")
        self.assertEqual(settings.pinelabs_payment_link_after_payment_display, PINELABS_PAYMENT_LINK_DEFAULT_DISPLAY)
        self.assertIsNone(settings.pinelabs_online_client_id)
        self.assertEqual(settings.pinelabs_online_base_url, PINELABS_ONLINE_BASE_URL)
        self.assertIsNone(settings.pinelabs_payment_link_callback_url)
        self.assertIn("pinelabs_online_client_secret", settings.cleared_secrets)

        self.assertEqual(settings.pinelabs_pos_mode, "Live")
        self.assertEqual(settings.pinelabs_merchant_id, "merchant")
        self.assertEqual(settings.pinelabs_base_url, "https://custom-pos.example")
        self.assertNotIn("pinelabs_security_token", settings.cleared_secrets)

    def test_disabled_pinelabs_resets_link_and_pos_fields(self):
        settings = self._settings(enable_pinelabs=0)

        PaymentOrchestratorSettings.reset_inactive_pinelabs_fields(settings)

        self.assertEqual(settings.enable_pinelabs_payment_link, 0)
        self.assertEqual(settings.enable_pinelabs_pos, 0)
        self.assertEqual(settings.enable_pinelabs_postback_processing, 0)
        self.assertEqual(settings.pinelabs_payment_link_mode, "Test")
        self.assertEqual(settings.pinelabs_pos_mode, "Test")
        self.assertIsNone(settings.pinelabs_online_client_id)
        self.assertIsNone(settings.pinelabs_merchant_id)
        self.assertEqual(settings.pinelabs_base_url, PINELABS_BASE_URL)
        self.assertEqual(settings.cleared_secrets, ["pinelabs_online_client_secret", "pinelabs_security_token"])


class EncounterStatusAfterPaymentTests(TestCase):
    def _intent(self, **overrides):
        values = {
            "name": "PI-0001",
            "reference_doctype": "Patient Encounter",
            "reference_name": "ENC-0001",
            "amount_requested": 100,
            "amount_paid": 100,
            "provider_payment_id": "pay_123",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def _fake_frappe(self, encounter_status="Payment Approvel Requested", status_active=1, save_hook=None):
        state = {
            "encounter_status": encounter_status,
            "set_calls": [],
            "comments": [],
            "errors": [],
        }

        def exists(doctype, name):
            return (doctype, name) in {
                ("Patient Encounter", "ENC-0001"),
                ("DocType", "SR Encounter Status"),
                ("SR Encounter Status", "PRX Requested"),
            }

        def get_value(doctype, name, fieldname):
            if doctype == "Patient Encounter" and fieldname == "sr_encounter_status":
                return state["encounter_status"]
            if doctype == "SR Encounter Status" and fieldname == "is_active":
                return status_active
            return None

        def get_doc(doctype, name, *, for_update=False):
            self.assertTrue(for_update)
            doc = SimpleNamespace(
                name=name,
                sr_encounter_status=state["encounter_status"],
                flags=SimpleNamespace(),
                add_comment=lambda comment_type, text: state["comments"].append((comment_type, text)),
            )

            def save(*, ignore_permissions=False):
                self.assertTrue(ignore_permissions)
                self.assertTrue(doc.flags.auto_pex_raise_on_error)
                if save_hook:
                    save_hook(doc)
                state["set_calls"].append(doc.sr_encounter_status)
                state["encounter_status"] = doc.sr_encounter_status

            doc.save = save
            return doc

        fake = SimpleNamespace(
            db=SimpleNamespace(exists=exists, get_value=get_value),
            get_meta=lambda doctype: SimpleNamespace(
                has_field=lambda fieldname: fieldname in {"sr_encounter_status", "is_active"}
            ),
            get_doc=get_doc,
            get_traceback=lambda: "test traceback",
            log_error=lambda message, title: state["errors"].append((message, title)),
        )
        return fake, state

    def test_full_payment_updates_configured_encounter_status(self):
        fake_frappe, state = self._fake_frappe()
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")

        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(self._intent())

        self.assertEqual(result, "PRX Requested")
        self.assertEqual(state["encounter_status"], "PRX Requested")
        self.assertEqual(len(state["set_calls"]), 1)
        self.assertIn("Payment Intent PI-0001", state["comments"][0][1])

    def test_save_hook_output_status_is_preserved_and_reported(self):
        def auto_pex_hook(doc):
            self.assertEqual(doc.sr_encounter_status, "PRX Requested")
            doc.sr_encounter_status = "Prx Ready"

        fake_frappe, state = self._fake_frappe(save_hook=auto_pex_hook)
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")
        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(self._intent())
            update_encounter_status_after_payment(self._intent(), was_fully_paid=True)

        self.assertEqual(result, "Prx Ready")
        self.assertEqual(state["encounter_status"], "Prx Ready")
        self.assertEqual(len(state["set_calls"]), 1)
        self.assertIn("changed to Prx Ready", state["comments"][0][1])

    def test_save_failure_propagates_with_encounter_error_context(self):
        def failing_hook(doc):
            raise ValueError("prescription failed")

        fake_frappe, state = self._fake_frappe(save_hook=failing_hook)
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")
        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ), self.assertRaisesRegex(ValueError, "prescription failed"):
            update_encounter_status_after_payment(self._intent())

        self.assertEqual(state["set_calls"], [])
        self.assertEqual(state["comments"], [])
        self.assertIn("ENC-0001", state["errors"][0][1])

    def test_already_at_target_does_not_save_again(self):
        fake_frappe, state = self._fake_frappe(encounter_status="PRX Requested")
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")
        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(self._intent())
        self.assertEqual(result, "PRX Requested")
        self.assertEqual(state["set_calls"], [])

    def test_full_payment_replaces_current_status_with_configured_status(self):
        fake_frappe, state = self._fake_frappe(encounter_status="PRX Ready")
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")

        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(self._intent())

        self.assertEqual(result, "PRX Requested")
        self.assertEqual(state["encounter_status"], "PRX Requested")
        self.assertEqual(len(state["set_calls"]), 1)

    def test_partial_payment_does_not_update_encounter_status(self):
        fake_frappe, state = self._fake_frappe()

        with patch("payment_orchestrator.logic.frappe", fake_frappe):
            result = update_encounter_status_after_payment(self._intent(amount_paid=99.99))

        self.assertIsNone(result)
        self.assertEqual(state["set_calls"], [])

    def test_duplicate_success_does_not_repeat_status_update(self):
        fake_frappe, state = self._fake_frappe()

        with patch("payment_orchestrator.logic.frappe", fake_frappe):
            result = update_encounter_status_after_payment(self._intent(), was_fully_paid=True)

        self.assertIsNone(result)
        self.assertEqual(state["set_calls"], [])

    def test_first_full_payment_uses_configured_status_without_hardcoded_allowlist(self):
        fake_frappe, state = self._fake_frappe(encounter_status="Ready to Dispatch")
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")

        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(self._intent())

        self.assertEqual(result, "PRX Requested")
        self.assertEqual(state["encounter_status"], "PRX Requested")
        self.assertEqual(len(state["set_calls"]), 1)

    def test_inactive_target_status_is_not_applied(self):
        fake_frappe, state = self._fake_frappe(status_active=0)
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")

        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(self._intent())

        self.assertIsNone(result)
        self.assertEqual(state["set_calls"], [])
        self.assertIn("inactive", state["errors"][0][0])

    def test_status_changed_after_request_is_not_overwritten(self):
        fake_frappe, state = self._fake_frappe(encounter_status="Ready to Dispatch")
        settings = SimpleNamespace(encounter_status_after_payment="PRX Requested")
        intent = self._intent(encounter_status_at_request="Draft")

        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.get_settings", return_value=settings
        ):
            result = update_encounter_status_after_payment(intent)

        self.assertIsNone(result)
        self.assertEqual(state["encounter_status"], "Ready to Dispatch")
        self.assertEqual(state["set_calls"], [])


class PaymentSuccessHardeningTests(TestCase):
    def test_unknown_payment_intent_is_ignored(self):
        payload = {
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_external",
                        "amount": 100,
                        "status": "captured",
                        "notes": {"payment_intent": "missing-intent"},
                    }
                }
            }
        }
        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args, **kwargs: False, get_value=lambda *args, **kwargs: None)
        )

        with patch("payment_orchestrator.logic.frappe", fake_frappe):
            result = process_provider_payment_success(payload)

        self.assertTrue(result["ignored"])
        self.assertIn("local Payment Intent", result["reason"])

    def test_paid_to_uses_mode_of_payment_account(self):
        intent = SimpleNamespace(
            company="Test Company",
            request_channel="Payment Link",
            payment_mode="Payment Link",
            gateway="Razorpay",
        )
        settings = SimpleNamespace(
            company="Test Company",
            default_mode_of_payment="Razorpay",
            default_receivable_account="Debtors - TC",
            default_advance_account="Customer Advances - TC",
        )

        with patch(
            "payment_orchestrator.logic.mode_of_payment_account",
            return_value="Razorpay Bank - TC",
        ):
            account = _resolve_paid_to_account(intent, settings, "Razorpay")

        self.assertEqual(account, "Razorpay Bank - TC")


class RefundWebhookTests(TestCase):
    def test_partial_refund_amount_is_passed_in_major_units(self):
        payload = {
            "event": "refund.processed",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_123",
                        "payment_id": "pay_123",
                        "amount": 2550,
                    }
                }
            },
        }

        with patch("payment_orchestrator.api.webhooks.process_provider_refund") as process_refund:
            _mark_refunded(payload)

        process_refund.assert_called_once_with(
            payment_id="pay_123",
            refund_id="rfnd_123",
            refund_amount=25.5,
            provider_status="refund.processed",
        )

    def test_refund_api_rejects_amount_above_remaining_refundable_amount(self):
        intent = SimpleNamespace(
            gateway="Razorpay",
            provider_payment_id="pay_123",
            amount_paid=100,
            amount_refunded=30,
            refund_status=None,
        )
        settings = SimpleNamespace(enable_refunds=1)
        fake_frappe = SimpleNamespace(
            get_doc=lambda doctype, name: intent,
            throw=lambda message: (_ for _ in ()).throw(Exception(message)),
        )

        with patch("payment_orchestrator.api.razorpay.frappe", fake_frappe), patch(
            "payment_orchestrator.api.razorpay.get_settings", return_value=settings
        ), patch("payment_orchestrator.api.razorpay.ensure_payment_action_permission"), patch(
            "payment_orchestrator.api.razorpay.ensure_payment_intent_action_permission"
        ):
            with self.assertRaisesRegex(Exception, "remaining refundable amount"):
                refund_payment("PI-0001", amount=71)


class WebhookIngressTests(TestCase):
    def test_invalid_razorpay_signature_is_rejected_before_event_insert(self):
        settings = SimpleNamespace(get_password=lambda fieldname: "webhook-secret")
        fake_frappe = SimpleNamespace(
            request=SimpleNamespace(get_data=lambda as_text=False: "{}"),
            get_request_header=lambda name: "bad-signature",
            local=SimpleNamespace(response={}),
            get_doc=lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("invalid webhook must not create an event")
            ),
        )

        with patch("payment_orchestrator.api.webhooks.frappe", fake_frappe), patch(
            "payment_orchestrator.api.webhooks.get_settings", return_value=settings
        ), patch(
            "payment_orchestrator.api.webhooks.is_razorpay_webhook_enabled", return_value=True
        ), patch(
            "payment_orchestrator.api.webhooks.verify_razorpay_webhook_signature", return_value=False
        ):
            result = razorpay_webhook()

        self.assertFalse(result["ok"])
        self.assertEqual(fake_frappe.local.response["http_status_code"], 400)

    def test_processing_failure_rolls_back_before_failed_event_is_saved(self):
        calls = []
        event = SimpleNamespace(
            name="EVT-0001",
            insert=lambda **kwargs: calls.append("insert"),
            db_set=lambda *args, **kwargs: calls.append("event_db_set"),
        )
        settings = SimpleNamespace(
            get_password=lambda fieldname: "webhook-secret",
            store_full_webhook_payload=0,
            enable_duplicate_webhook_guard=1,
        )
        fake_frappe = SimpleNamespace(
            request=SimpleNamespace(get_data=lambda as_text=False: '{"event":"payment.captured"}'),
            get_request_header=lambda name: "valid-signature",
            local=SimpleNamespace(response={}),
            get_doc=lambda *args, **kwargs: event,
            get_traceback=lambda: "processing traceback",
            db=SimpleNamespace(
                db_type="mariadb",
                sql=lambda *args: [(1,)],
                commit=lambda: calls.append("commit"),
                rollback=lambda: calls.append("rollback"),
                exists=lambda *args, **kwargs: False,
                set_value=lambda *args, **kwargs: calls.append("failed_event_saved"),
            ),
        )

        with patch("payment_orchestrator.api.webhooks.frappe", fake_frappe), patch(
            "payment_orchestrator.api.webhooks.get_settings", return_value=settings
        ), patch(
            "payment_orchestrator.api.webhooks.is_razorpay_webhook_enabled", return_value=True
        ), patch(
            "payment_orchestrator.api.webhooks.verify_razorpay_webhook_signature", return_value=True
        ), patch(
            "payment_orchestrator.api.webhooks._dispatch_event", side_effect=RuntimeError("processing failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "processing failed"):
                razorpay_webhook()

        rollback_index = calls.index("rollback")
        save_index = calls.index("failed_event_saved")
        self.assertLess(rollback_index, save_index)
        self.assertEqual(calls[-1], "commit")


class ReferenceDashboardTests(TestCase):
    def test_no_payment_intents_returns_no_history_without_summary_write(self):
        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args: True),
        )

        with patch("payment_orchestrator.api.dashboard.frappe", fake_frappe), patch(
            "payment_orchestrator.api.dashboard.is_doctype_enabled", return_value=True
        ), patch(
            "payment_orchestrator.api.dashboard.ensure_reference_read_permission"
        ), patch(
            "payment_orchestrator.api.dashboard._get_reference_intents", return_value=[]
        ), patch(
            "payment_orchestrator.api.dashboard.update_reference_payment_summary"
        ) as update_summary, patch(
            "payment_orchestrator.api.dashboard.get_settings",
            return_value=SimpleNamespace(default_currency="INR"),
        ):
            result = _get_reference_dashboard("Patient Encounter", "HLC-ENC-NO-PAYMENT")

        self.assertFalse(result["has_history"])
        self.assertEqual(result["intents"], [])
        self.assertEqual(result["summary"]["total_paid"], 0)
        update_summary.assert_not_called()

    def test_payment_intent_returns_history_and_refreshes_summary(self):
        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args: True),
        )
        intents = [{"name": "PI-0001", "currency": "INR"}]
        summary = {
            "total_requested": 100,
            "total_paid": 100,
            "total_allocated": 0,
            "total_unallocated": 100,
        }

        with patch("payment_orchestrator.api.dashboard.frappe", fake_frappe), patch(
            "payment_orchestrator.api.dashboard.is_doctype_enabled", return_value=True
        ), patch(
            "payment_orchestrator.api.dashboard.ensure_reference_read_permission"
        ), patch(
            "payment_orchestrator.api.dashboard._get_reference_intents", return_value=intents
        ), patch(
            "payment_orchestrator.api.dashboard.update_reference_payment_summary",
            return_value=summary,
        ) as update_summary, patch(
            "payment_orchestrator.api.dashboard.get_settings",
            return_value=SimpleNamespace(default_currency="INR"),
        ):
            result = _get_reference_dashboard("Patient Encounter", "HLC-ENC-PAID")

        self.assertTrue(result["has_history"])
        self.assertEqual(result["intents"], intents)
        self.assertEqual(result["summary"]["total_paid"], 100)
        update_summary.assert_called_once_with("Patient Encounter", "HLC-ENC-PAID", persist=False)

    def test_sales_invoice_uses_scoped_filters_and_deduplicates_intents(self):
        direct = {
            "name": "PI-DIRECT",
            "modified": datetime(2026, 7, 13, 10, 0),
        }
        linked = {
            "name": "PI-LINKED",
            "modified": datetime(2026, 7, 13, 11, 0),
        }
        calls = []

        def get_all(doctype, **kwargs):
            calls.append(kwargs)
            if kwargs["filters"] == {
                "reference_doctype": "Sales Invoice",
                "reference_name": "SRI-2627-000016",
            }:
                return [direct]
            if kwargs["filters"] == {"sales_invoice": "SRI-2627-000016"}:
                return [linked, direct]
            return [{"name": "PI-OTHER-INVOICE"}]

        query_args = {
            "fields": ["name", "modified"],
            "order_by": "modified desc",
            "limit": 20,
        }
        fake_frappe = SimpleNamespace(get_all=get_all)

        with patch("payment_orchestrator.api.dashboard.frappe", fake_frappe):
            intents = _get_reference_intents(
                "Sales Invoice", "SRI-2627-000016", query_args
            )

        self.assertEqual([row["name"] for row in intents], ["PI-LINKED", "PI-DIRECT"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("or_filters" not in call for call in calls))

    def test_other_reference_doctypes_keep_exact_reference_filter(self):
        calls = []
        fake_frappe = SimpleNamespace(
            get_all=lambda doctype, **kwargs: calls.append(kwargs) or []
        )
        query_args = {"fields": ["name"], "order_by": "modified desc", "limit": 20}

        with patch("payment_orchestrator.api.dashboard.frappe", fake_frappe):
            _get_reference_intents(
                "Patient Encounter", "HLC-ENC-2026-00110", query_args
            )

        self.assertEqual(
            calls[0]["filters"],
            {
                "reference_doctype": "Patient Encounter",
                "reference_name": "HLC-ENC-2026-00110",
            },
        )


class PaymentActionAccessTests(TestCase):
    def test_payment_action_roles_fall_back_to_legacy_account_roles(self):
        settings = SimpleNamespace(allowed_payment_action_roles=[], allowed_payment_action_role_profiles=[])

        self.assertEqual(
            payment_action_roles(settings),
            {"Accounts Manager", "Accounts User", "System Manager"},
        )

    def test_payment_action_roles_use_configured_rows(self):
        settings = SimpleNamespace(
            allowed_payment_action_roles=[SimpleNamespace(role="Payment Action User")],
            allowed_payment_action_role_profiles=[],
        )

        self.assertEqual(payment_action_roles(settings), {"Payment Action User"})

    def test_payment_action_role_profiles_use_configured_rows(self):
        settings = SimpleNamespace(
            allowed_payment_action_roles=[],
            allowed_payment_action_role_profiles=[SimpleNamespace(role_profile="Vobiz Agent")],
        )

        self.assertEqual(payment_action_role_profiles(settings), {"Vobiz Agent"})

    def test_has_payment_action_permission_allows_matching_role_profile(self):
        settings = SimpleNamespace(
            allowed_payment_action_roles=[SimpleNamespace(role="Payment Action User")],
            allowed_payment_action_role_profiles=[SimpleNamespace(role_profile="Vobiz Agent")],
        )
        fake_frappe = SimpleNamespace(
            get_roles=lambda user=None: ["Vobiz Agent"],
            db=SimpleNamespace(get_value=lambda *args, **kwargs: "Vobiz Agent"),
        )

        with patch("payment_orchestrator.api.common.validation.frappe", fake_frappe):
            self.assertTrue(has_payment_action_permission(user="agent@example.com", settings=settings))

    def test_has_payment_action_permission_rejects_unconfigured_user(self):
        settings = SimpleNamespace(
            allowed_payment_action_roles=[SimpleNamespace(role="Payment Action User")],
            allowed_payment_action_role_profiles=[SimpleNamespace(role_profile="Billing Agent")],
        )
        fake_frappe = SimpleNamespace(
            get_roles=lambda user=None: ["Vobiz Agent"],
            db=SimpleNamespace(get_value=lambda *args, **kwargs: "Vobiz Agent"),
        )

        with patch("payment_orchestrator.api.common.validation.frappe", fake_frappe):
            self.assertFalse(has_payment_action_permission(user="agent@example.com", settings=settings))


class ModeOfPaymentResolutionTests(TestCase):
    def _settings(self, **overrides):
        defaults = {
            "default_mode_of_payment": "Razorpay",
            "pos_mode_of_payment": "Pine Labs POS",
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def _intent(self, gateway, payment_mode):
        return SimpleNamespace(gateway=gateway, payment_mode=payment_mode, request_channel=payment_mode)

    def _resolve(self, intent, settings):
        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args, **kwargs: True),
            get_doc=lambda *args, **kwargs: None,
        )
        with patch("payment_orchestrator.logic.frappe", fake_frappe), patch(
            "payment_orchestrator.logic.ensure_mode_of_payment",
            side_effect=lambda mode: mode,
        ):
            return _resolve_mode_of_payment(intent, settings)

    def test_razorpay_link_and_qr_use_razorpay_mode_of_payment(self):
        settings = self._settings()

        self.assertEqual(self._resolve(self._intent("Razorpay", "Payment Link"), settings), "Razorpay")
        self.assertEqual(self._resolve(self._intent("Razorpay", "QR Code"), settings), "Razorpay")

    def test_razorpay_pos_uses_razorpay_pos_mode_of_payment(self):
        self.assertEqual(
            self._resolve(self._intent("Razorpay", "POS"), self._settings()),
            "Razorpay POS",
        )

    def test_pinelabs_link_and_qr_use_pinelabs_mode_of_payment(self):
        settings = self._settings()

        self.assertEqual(self._resolve(self._intent("Pine Labs", "Payment Link"), settings), "Pine Labs")
        self.assertEqual(self._resolve(self._intent("Pine Labs", "QR Code"), settings), "Pine Labs")

    def test_pinelabs_pos_uses_pinelabs_pos_mode_of_payment(self):
        self.assertEqual(
            self._resolve(self._intent("Pine Labs", "POS"), self._settings()),
            "Pine Labs POS",
        )


class EnsureModeOfPaymentTests(TestCase):
    def test_empty_mode_is_ignored(self):
        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args, **kwargs: False),
            get_doc=lambda *args, **kwargs: None,
        )

        with patch("payment_orchestrator.utils.frappe", fake_frappe):
            self.assertIsNone(ensure_mode_of_payment(""))

    def test_existing_mode_is_returned_without_insert(self):
        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args, **kwargs: True),
            get_doc=lambda *args, **kwargs: self.fail("get_doc should not be called"),
        )

        with patch("payment_orchestrator.utils.frappe", fake_frappe):
            self.assertEqual(ensure_mode_of_payment("Razorpay"), "Razorpay")

    def test_missing_mode_is_created_enabled(self):
        inserted = []

        class FakeDoc(dict):
            def insert(self, ignore_permissions=False):
                inserted.append((dict(self), ignore_permissions))

        fake_frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args, **kwargs: False),
            get_doc=lambda values: FakeDoc(values),
        )

        with patch("payment_orchestrator.utils.frappe", fake_frappe):
            self.assertEqual(ensure_mode_of_payment("Pine Labs POS"), "Pine Labs POS")

        self.assertEqual(inserted, [({
            "doctype": "Mode of Payment",
            "mode_of_payment": "Pine Labs POS",
            "enabled": 1,
        }, True)])


class WhatsAppPaymentNotificationTests(TestCase):
    def test_normalize_mobile_defaults_indian_ten_digit_numbers(self):
        self.assertEqual(normalize_mobile("98765 43210"), "919876543210")
        self.assertEqual(normalize_mobile("+91-98765-43210"), "919876543210")

    def test_payment_link_message_contains_payment_url_and_reference(self):
        intent = SimpleNamespace(
            amount_requested=10,
            currency="INR",
            payment_mode="Payment Link",
            payment_link_url="https://rzp.io/rzp/test",
            qr_code_url=None,
            reference_doctype="Patient Encounter",
            reference_name="HLC-ENC-1",
            party_name="Test Patient",
            company="Test Clinic",
        )

        message = build_payment_whatsapp_message(intent, {"display_name": "Test Patient"})

        self.assertIn("₹ 10.00", message)
        self.assertIn("https://rzp.io/rzp/test", message)
        self.assertIn("Reference: Patient Encounter HLC-ENC-1", message)

    def test_pos_instruction_does_not_require_link(self):
        intent = SimpleNamespace(payment_mode="POS", payment_link_url=None, qr_code_url=None)

        self.assertIn("POS terminal", payment_instruction(intent))

    def test_qr_uses_image_transport_for_interakt(self):
        intent = SimpleNamespace(name="PI-1", payment_mode="QR Code", qr_code_url="https://rzp.io/rzp/test")
        fake_frappe = SimpleNamespace(db=SimpleNamespace(get_value=lambda *args, **kwargs: "Interakt"))

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe), patch(
            "payment_orchestrator.notifications.whatsapp.interakt_qr_image_url",
            return_value="https://interakt.example/payment-qr-PI-1.png",
        ):
            self.assertEqual(
                payment_whatsapp_transport(intent, "WA Account"),
                ("Image", "https://interakt.example/payment-qr-PI-1.png"),
            )

    def test_whatsapp_guard_allows_payment_link_with_url(self):
        intent = SimpleNamespace(payment_mode="Payment Link", payment_link_url="https://rzp.io/rzp/test", qr_code_url=None)

        ensure_whatsapp_supported_payment_intent(intent)

    def test_whatsapp_guard_rejects_payment_link_without_url(self):
        intent = SimpleNamespace(payment_mode="Payment Link", payment_link_url=None, qr_code_url=None)

        with self._whatsapp_throw_patch(), self.assertRaisesRegex(Exception, "payment link URL is missing"):
            ensure_whatsapp_supported_payment_intent(intent)

    def test_whatsapp_guard_allows_qr_code_with_url(self):
        intent = SimpleNamespace(payment_mode="QR Code", payment_link_url=None, qr_code_url="https://rzp.io/rzp/test")

        ensure_whatsapp_supported_payment_intent(intent)

    def test_whatsapp_guard_rejects_qr_code_without_url(self):
        intent = SimpleNamespace(payment_mode="QR Code", payment_link_url=None, qr_code_url=None)

        with self._whatsapp_throw_patch(), self.assertRaisesRegex(Exception, "QR code URL is missing"):
            ensure_whatsapp_supported_payment_intent(intent)

    def test_whatsapp_guard_rejects_pos_and_unknown_modes(self):
        for payment_mode in ("POS", "Checkout", "Manual Share", ""):
            with self.subTest(payment_mode=payment_mode):
                intent = SimpleNamespace(payment_mode=payment_mode, payment_link_url="https://example.com", qr_code_url="https://example.com")
                with self._whatsapp_throw_patch(), self.assertRaisesRegex(Exception, "Payment Link and QR Code"):
                    ensure_whatsapp_supported_payment_intent(intent)

    def test_whatsapp_audit_values_are_plain_strings(self):
        with patch("payment_orchestrator.notifications.whatsapp.now_datetime", return_value=datetime(2026, 7, 7, 10, 0, 0)):
            values = payment_whatsapp_audit_values(
                recipient={"mobile_no": "919876543210"},
                channel_account="SRIAAS ODIA",
                message="787",
                content_type="Image",
                status="Sent",
                error=None,
            )

        self.assertEqual(values["last_whatsapp_recipient"], "919876543210")
        self.assertEqual(values["last_whatsapp_channel_account"], "SRIAAS ODIA")
        self.assertEqual(values["last_whatsapp_message"], "787")
        self.assertEqual(values["last_whatsapp_content_type"], "Image")
        self.assertEqual(values["whatsapp_send_status"], "Sent")
        self.assertIsNone(values["last_whatsapp_error"])
        self.assertIn("last_whatsapp_sent_on", values)

    def test_successful_template_fallback_does_not_store_last_error(self):
        with patch("payment_orchestrator.notifications.whatsapp.now_datetime", return_value=datetime(2026, 7, 7, 10, 0, 0)):
            values = payment_whatsapp_audit_values(
                recipient={"mobile_no": "919876543210"},
                channel_account="Siya Ayurveda",
                message="391",
                content_type="Template",
                status="Sent",
                error=None,
            )

        self.assertEqual(values["last_whatsapp_content_type"], "Template")
        self.assertEqual(values["whatsapp_send_status"], "Sent")
        self.assertIsNone(values["last_whatsapp_error"])

    def test_delivery_audit_values_clear_error_for_success_status(self):
        values = payment_whatsapp_delivery_audit_values(
            SimpleNamespace(delivery_status="Read", raw_payload='{"error":"old provider error"}')
        )

        self.assertEqual(values["whatsapp_send_status"], "Read")
        self.assertIsNone(values["last_whatsapp_error"])

    def test_delivery_audit_values_store_failed_error(self):
        values = payment_whatsapp_delivery_audit_values(
            SimpleNamespace(
                delivery_status="Failed",
                raw_payload='{"error":{"message":"Recipient phone number is invalid"}}',
                raw_transport_payload=None,
            )
        )

        self.assertEqual(values["whatsapp_send_status"], "Failed")
        self.assertEqual(values["last_whatsapp_error"], "Recipient phone number is invalid")

    def test_template_fallback_error_detection(self):
        self.assertTrue(is_template_fallback_error("WhatsApp only allows free-text replies within 24 hours"))
        self.assertTrue(is_template_fallback_error("outside customer service window"))
        self.assertTrue(is_template_fallback_error("Use the Template button"))
        self.assertFalse(is_template_fallback_error("Interakt API Key is not configured"))
        self.assertFalse(is_template_fallback_error("mediaUrl should contain valid public URLs"))

    def test_payment_template_payload_uses_four_approved_variables(self):
        intent = SimpleNamespace(
            amount_requested=10,
            currency="INR",
            payment_link_url="https://rzp.io/rzp/test123",
            qr_code_url=None,
            reference_doctype="Patient Encounter",
            reference_name="HLC-ENC-2026-00106",
            party_name="Jitendra Kumar",
            company="SR Institute of Advanced Ayurvedic Sciences Private Limited",
        )
        settings = SimpleNamespace(
            enable_whatsapp_template_fallback=1,
            whatsapp_payment_request_template="payment_request",
            whatsapp_template_language="en",
        )
        fake_frappe = SimpleNamespace(
            get_single=lambda doctype: settings,
            defaults=SimpleNamespace(get_user_default=lambda key: None),
            throw=lambda message: (_ for _ in ()).throw(Exception(str(message))),
        )

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe):
            payload = build_payment_template_payload(intent, {"display_name": "Jitendra Kumar"})

        self.assertEqual(payload["template_name"], "payment_request")
        self.assertEqual(payload["language_code"], "en")
        self.assertEqual(
            payload["body_values"],
            [
                "Jitendra Kumar",
                "SR Institute of Advanced Ayurvedic Sciences Private Limited",
                "Amount: ₹ 10.00 | Reference: Patient Encounter HLC-ENC-2026-00106",
                "https://rzp.io/rzp/test123",
            ],
        )
        self.assertIn("Payment details:", payload["body_preview"])

    def test_payment_template_name_uses_qr_template_when_present(self):
        settings = SimpleNamespace(
            whatsapp_payment_request_template="payment_request",
            whatsapp_qr_code_template="payment_qr_request",
        )

        self.assertEqual(
            payment_template_name_for_intent(settings, SimpleNamespace(payment_mode="Payment Link")),
            "payment_request",
        )
        self.assertEqual(
            payment_template_name_for_intent(settings, SimpleNamespace(payment_mode="QR Code")),
            "payment_qr_request",
        )

    def test_payment_template_name_falls_back_to_link_template_for_qr(self):
        settings = SimpleNamespace(
            whatsapp_payment_request_template="payment_request",
            whatsapp_qr_code_template="",
        )

        self.assertEqual(
            payment_template_name_for_intent(settings, SimpleNamespace(payment_mode="QR Code")),
            "payment_request",
        )

    def test_find_approved_whatsapp_template_matches_exact_name(self):
        templates = [
            {"name": "payment_request_32", "display_name": "payment_request", "language_code": "en", "languages": ["en"]},
        ]

        match = find_approved_whatsapp_template(templates, "payment_request_32", "en")

        self.assertEqual(match["name"], "payment_request_32")

    def test_resolve_approved_payment_template_accepts_display_name_alias(self):
        template = {"template_name": "payment_request", "language_code": "en"}
        approved = [
            {"name": "payment_request_32", "display_name": "payment_request", "language_code": "en", "languages": ["en"]},
        ]

        with patch("payment_orchestrator.notifications.whatsapp.fetch_approved_whatsapp_templates", return_value=approved):
            resolved = resolve_approved_payment_template("SRIAAS ODIA", template)

        self.assertEqual(resolved["template_name"], "payment_request_32")
        self.assertEqual(resolved["configured_template_name"], "payment_request")

    def test_payment_template_body_preview_matches_approved_shape(self):
        preview = payment_template_body_preview([
            "Jitendra Kumar",
            "SR Institute",
            "Amount: ₹ 10.00 | Reference: Patient Encounter HLC-ENC-1",
            "https://rzp.io/rzp/test123",
        ])

        self.assertIn("Dear Jitendra Kumar,", preview)
        self.assertIn("This is a payment request from SR Institute.", preview)
        self.assertIn("Please use the secure payment link below", preview)
        self.assertIn("Thank you.", preview)

    def test_payment_template_body_preview_for_qr_mentions_image(self):
        preview = payment_template_body_preview(
            [
                "Jitendra Kumar",
                "SR Institute",
                "Amount: â‚¹ 10.00 | Reference: Patient Encounter HLC-ENC-1",
                "https://api.razorpay.com/v1/l/qrcode/qr_123",
            ],
            is_qr=True,
        )

        self.assertIn("Please scan the QR image above", preview)
        self.assertIn("https://api.razorpay.com/v1/l/qrcode/qr_123", preview)

    def _whatsapp_throw_patch(self):
        return patch(
            "payment_orchestrator.api.whatsapp.frappe.throw",
            side_effect=lambda message: (_ for _ in ()).throw(Exception(str(message))),
        )

    def test_existing_active_conversation_channel_wins(self):
        fake_frappe = self._fake_channel_frappe(
            conversations=[SimpleNamespace(channel_account="Existing Interakt")],
            accounts={"Existing Interakt": self._account("Interakt", 1, "Active")},
            default_channel="Default Interakt",
        )

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe):
            self.assertEqual(
                resolve_payment_channel_account({"mobile_no": "919876543210"}, contact="CONTACT-1"),
                "Existing Interakt",
            )

    def test_default_channel_is_used_when_no_existing_conversation(self):
        fake_frappe = self._fake_channel_frappe(
            conversations=[],
            accounts={"Default Interakt": self._account("Interakt", 1, "Active")},
            default_channel="Default Interakt",
        )

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe):
            self.assertEqual(
                resolve_payment_channel_account({"mobile_no": "919876543210"}, contact="CONTACT-1"),
                "Default Interakt",
            )

    def test_invalid_existing_conversation_channel_is_skipped(self):
        fake_frappe = self._fake_channel_frappe(
            conversations=[
                SimpleNamespace(channel_account="Inactive Interakt"),
                SimpleNamespace(channel_account="Personal WA"),
                SimpleNamespace(channel_account="Existing Interakt"),
            ],
            accounts={
                "Inactive Interakt": self._account("Interakt", 0, "Active"),
                "Personal WA": self._account("Personal", 1, "Active"),
                "Existing Interakt": self._account("Interakt", 1, "Active"),
            },
            default_channel="Default Interakt",
        )

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe):
            self.assertEqual(
                resolve_payment_channel_account({"mobile_no": "919876543210"}, contact="CONTACT-1"),
                "Existing Interakt",
            )

    def test_missing_conversation_and_default_channel_raises_clear_error(self):
        fake_frappe = self._fake_channel_frappe(conversations=[], accounts={}, default_channel=None)

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe):
            with self.assertRaisesRegex(Exception, "No active WhatsApp conversation found"):
                resolve_payment_channel_account({"mobile_no": "919876543210"}, contact="CONTACT-1")

    def test_invalid_default_channel_raises_clear_error(self):
        fake_frappe = self._fake_channel_frappe(
            conversations=[],
            accounts={"Default Interakt": self._account("Interakt", 0, "Active")},
            default_channel="Default Interakt",
        )

        with patch("payment_orchestrator.notifications.whatsapp.frappe", fake_frappe):
            with self.assertRaisesRegex(Exception, "inactive, disconnected, or not an Interakt"):
                resolve_payment_channel_account({"mobile_no": "919876543210"}, contact="CONTACT-1")

    def _fake_channel_frappe(self, conversations, accounts, default_channel):
        def get_value(doctype, filters=None, fieldname=None, **kwargs):
            if doctype == "Chat Channel Account":
                return accounts.get(filters)
            if doctype == "Chat Contact":
                return "CONTACT-1"
            return None

        return SimpleNamespace(
            db=SimpleNamespace(get_value=get_value),
            get_meta=lambda doctype: SimpleNamespace(has_field=lambda fieldname: fieldname == "status"),
            get_all=lambda *args, **kwargs: conversations,
            get_single=lambda doctype: SimpleNamespace(default_whatsapp_channel_account=default_channel),
            throw=lambda message: (_ for _ in ()).throw(Exception(str(message))),
            _=lambda message: message,
        )

    def _account(self, channel_type, is_active, connector_status):
        return SimpleNamespace(
            channel_type=channel_type,
            is_active=is_active,
            connector_status=connector_status,
        )


class GatewayModeFlagTests(TestCase):
    def _settings(self, **overrides):
        defaults = {
            "provider_enabled": 1,
            "enable_payment_links": 1,
            "enable_pos_payments": 1,
            "enable_razorpay": 1,
            "enable_razorpay_payment_link": 1,
            "enable_razorpay_qr_code": 0,
            "enable_razorpay_pos": 0,
            "enable_pinelabs": 1,
            "enable_pinelabs_payment_link": 0,
            "enable_pinelabs_pos": 1,
            "provider_mode": "Test",
            "razorpay_payment_link_mode": "Live",
            "razorpay_qr_code_mode": "Test",
            "razorpay_pos_mode": "Test",
            "pinelabs_payment_link_mode": "Live",
            "pinelabs_pos_mode": "Test",
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_gateway_enabled_requires_provider_and_gateway_flag(self):
        self.assertTrue(is_gateway_enabled("Razorpay", settings=self._settings()))
        self.assertFalse(is_gateway_enabled("Razorpay", settings=self._settings(provider_enabled=0)))
        self.assertFalse(is_gateway_enabled("Pine Labs", settings=self._settings(enable_pinelabs=0)))

    def test_default_gateway_mode_matrix(self):
        settings = self._settings()

        self.assertTrue(is_razorpay_payment_link_enabled(settings=settings))
        self.assertFalse(is_gateway_mode_enabled("Razorpay", "QR Code", settings=settings))
        self.assertFalse(is_gateway_mode_enabled("Razorpay", "POS", settings=settings))
        self.assertFalse(is_pinelabs_payment_link_enabled(settings=settings))
        self.assertTrue(is_pinelabs_pos_enabled(settings=settings))

    def test_global_mode_switches_override_gateway_mode_flags(self):
        self.assertFalse(
            is_razorpay_payment_link_enabled(settings=self._settings(enable_payment_links=0))
        )
        self.assertFalse(
            is_pinelabs_pos_enabled(settings=self._settings(enable_pos_payments=0))
        )

    def test_provider_mode_is_resolved_per_gateway_payment_mode(self):
        settings = self._settings()

        self.assertEqual(get_provider_mode_for_gateway_mode("Razorpay", "Payment Link", settings), "Live")
        self.assertEqual(get_provider_mode_for_gateway_mode("Razorpay", "QR Code", settings), "Test")
        self.assertEqual(get_provider_mode_for_gateway_mode("Razorpay", "POS", settings), "Test")
        self.assertEqual(get_provider_mode_for_gateway_mode("Pine Labs", "Payment Link", settings), "Live")
        self.assertEqual(get_provider_mode_for_gateway_mode("Pine Labs", "POS", settings), "Test")


class RazorpayClientCredentialModeTests(TestCase):
    def _settings(self):
        class Settings(SimpleNamespace):
            def get_password(self, fieldname, raise_exception=False):
                return {
                    "razorpay_test_key_secret": "test_secret",
                    "razorpay_live_key_secret": "live_secret",
                    "key_secret": "legacy_secret",
                }.get(fieldname)

        return Settings(
            api_base_url="https://api.razorpay.com/v1",
            razorpay_test_key_id="rzp_test_key",
            razorpay_live_key_id="rzp_live_key",
            key_id="legacy_key",
        )

    def test_client_uses_test_credentials_for_test_mode(self):
        client = RazorpayClient(settings=self._settings(), mode="Test")

        self.assertEqual(client._key_id(), "rzp_test_key")
        self.assertEqual(client._key_secret(), "test_secret")

    def test_client_uses_live_credentials_for_live_mode(self):
        client = RazorpayClient(settings=self._settings(), mode="Live")

        self.assertEqual(client._key_id(), "rzp_live_key")
        self.assertEqual(client._key_secret(), "live_secret")


class PineLabsPaymentLinkAdapterTests(TestCase):
    def _settings(self, secret=None, **overrides):
        class Settings(SimpleNamespace):
            def get_password(self, fieldname, raise_exception=False):
                return secret

        defaults = {
            "pinelabs_online_client_id": "client-id",
            "pinelabs_payment_link_allowed_methods": "CARD,UPI",
            "pinelabs_payment_link_after_payment_display": PINELABS_PAYMENT_LINK_DEFAULT_DISPLAY,
        }
        defaults.update(overrides)
        return Settings(**defaults)

    def test_adapter_requires_online_credentials(self):
        adapter = PineLabsPaymentLinkAdapter(settings=self._settings(secret=None))

        with patch("frappe.throw", side_effect=Exception) as throw:
            with self.assertRaises(Exception):
                adapter.ensure_available()

        throw.assert_called_once()
        self.assertIn("Client Secret", throw.call_args.args[0])

    def test_build_payload_matches_pinelabs_payment_link_shape(self):
        adapter = PineLabsPaymentLinkAdapter(settings=self._settings(secret="secret"))
        intent = SimpleNamespace(
            name="PI-0001",
            amount_requested=125.5,
            currency="INR",
            reference_doctype="Sales Invoice",
            reference_name="SINV-0001",
            request_type="Against Invoice",
            expires_on=datetime(2026, 1, 1, 12, 30),
            party_name="Test Customer",
            party_email="test@example.com",
            party_mobile="9876543210",
            party="CUST-0001",
        )

        payload = adapter.build_payload(intent, {"allow_partial": True})

        self.assertEqual(payload["amount"], {"value": 12550, "currency": "INR"})
        self.assertEqual(payload["merchant_payment_link_reference"], "PI-0001")
        self.assertEqual(payload["allowed_payment_methods"], ["CARD", "UPI"])
        self.assertFalse(payload["part_payment"])
        self.assertEqual(payload["customer"]["mobile_number"], "9876543210")
        self.assertNotIn("callback_url", payload)
        self.assertNotIn("failure_callback_url", payload)

    def test_build_payload_can_send_orchestrator_callback_urls(self):
        adapter = PineLabsPaymentLinkAdapter(settings=self._settings(
            secret="secret",
            pinelabs_payment_link_after_payment_display="Payment Orchestrator Page",
        ))
        intent = SimpleNamespace(
            name="PI-0001",
            amount_requested=1,
            currency="INR",
            reference_doctype="Sales Invoice",
            reference_name="SINV-0001",
            request_type="Against Invoice",
            expires_on=None,
            party_name="Test Customer",
            party_email="test@example.com",
            party_mobile="9876543210",
            party="CUST-0001",
        )

        with patch("payment_orchestrator.provider.pinelabs.payment_link.get_public_webhook_url", return_value="https://site.example/api/method/payment_orchestrator.api.webhooks.pinelabs"):
            payload = adapter.build_payload(intent, {"allow_partial": False})

        self.assertEqual(payload["callback_url"], "https://site.example/api/method/payment_orchestrator.api.webhooks.pinelabs")
        self.assertEqual(payload["failure_callback_url"], "https://site.example/api/method/payment_orchestrator.api.webhooks.pinelabs")

    def test_merchant_details_error_is_actionable(self):
        settings = self._settings(
            secret="secret",
            pinelabs_payment_link_mode="Test",
            pinelabs_online_base_url="https://pluraluat.v2.pinepg.in",
        )

        message = format_online_api_error(
            500,
            {"code": "INTERNAL_ERROR", "message": "Could not fetch merchant details"},
            settings,
        )

        self.assertIn("Could not fetch merchant details", message)
        self.assertIn("Client ID and Client Secret are mapped", message)
        self.assertIn("Payment Links are enabled", message)
        self.assertIn("Test", message)


class RazorpayWebhookPayloadTests(TestCase):
    def test_payment_link_paid_without_nested_payment_resolves_link_context(self):
        payload = {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {
                    "entity": {
                        "id": "plink_123",
                        "amount": 100,
                        "amount_paid": 100,
                        "status": "paid",
                        "notes": {"payment_intent": "PI-0001"},
                    }
                }
            },
        }

        entity = _extract_payment_entity(payload)

        self.assertEqual(entity["id"], "plink_123")
        self.assertEqual(entity["payment_link_id"], "plink_123")
        self.assertEqual(entity["amount"], 100)
        self.assertEqual(entity["notes"]["payment_intent"], "PI-0001")

    def test_payment_link_paid_nested_payment_inherits_link_notes(self):
        payload = {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {
                    "entity": {
                        "id": "plink_123",
                        "amount": 100,
                        "amount_paid": 100,
                        "status": "paid",
                        "notes": {"payment_intent": "PI-0001"},
                        "payments": [{"id": "pay_123", "status": "captured"}],
                    }
                }
            },
        }

        entity = _extract_payment_entity(payload)

        self.assertEqual(entity["id"], "pay_123")
        self.assertEqual(entity["payment_link_id"], "plink_123")
        self.assertEqual(entity["amount"], 100)
        self.assertEqual(entity["notes"]["payment_intent"], "PI-0001")

    def test_qr_code_credited_payment_inherits_qr_context(self):
        payload = {
            "event": "qr_code.credited",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_123",
                        "amount": 200,
                        "status": "captured",
                        "notes": {},
                    }
                },
                "qr_code": {
                    "entity": {
                        "id": "qr_123",
                        "notes": {"payment_intent": "PI-QR-0001"},
                    }
                },
            },
        }

        entity = _extract_payment_entity(payload)

        self.assertEqual(entity["id"], "pay_123")
        self.assertEqual(entity["qr_code_id"], "qr_123")
        self.assertEqual(entity["amount"], 200)
        self.assertEqual(entity["notes"]["payment_intent"], "PI-QR-0001")


class PineLabsAmountTests(TestCase):
    def test_transaction_data_amount_is_minor_units(self):
        response = {"TransactionData": [{"Tag": "Amount", "Value": "500"}]}

        self.assertEqual(pinelabs_amount(response), 5)

    def test_top_level_amount_is_minor_units(self):
        response = {"Amount": "12550"}

        self.assertEqual(pinelabs_amount(response), 125.5)


class PineLabsPOSRequestTypeTests(TestCase):
    def test_sales_invoice_defaults_to_against_invoice(self):
        self.assertEqual(resolve_pos_request_type("Sales Invoice"), "Against Invoice")

    def test_patient_encounter_defaults_to_advance(self):
        self.assertEqual(resolve_pos_request_type("Patient Encounter"), "Advance")

    def test_patient_encounter_allows_against_invoice(self):
        self.assertEqual(resolve_pos_request_type("Patient Encounter", "Against Invoice"), "Against Invoice")


class RazorpayQRCodeAdapterTests(TestCase):
    def test_create_qr_code_payload_is_single_use_fixed_amount(self):
        settings = SimpleNamespace(api_base_url="https://api.razorpay.com/v1")
        adapter = RazorpayQRCodeAdapter(settings=settings)
        intent = SimpleNamespace(
            name="PI-QR-0001",
            amount_requested=2,
            currency="INR",
            reference_doctype="Sales Invoice",
            reference_name="SINV-0001",
            request_type="Against Invoice",
            expires_on=datetime(2026, 1, 1, 12, 30),
            db_set=lambda *args, **kwargs: None,
            reload=lambda: None,
        )

        with patch.object(adapter.client, "create_qr_code", return_value={
            "id": "qr_123",
            "image_url": "https://rzp.io/rzp/qr123",
            "status": "active",
            "close_by": 1767270600,
        }) as create_qr, patch(
            "payment_orchestrator.provider.razorpay.qr_code.resolve_qr_image_url",
            return_value="https://api.razorpay.com/v1/l/qrcode/qr_123",
        ):
            adapter.create(intent, {"party": "CUST-0001"})

        payload = create_qr.call_args.args[0]
        self.assertEqual(payload["type"], "upi_qr")
        self.assertEqual(payload["usage"], "single_use")
        self.assertTrue(payload["fixed_amount"])
        self.assertEqual(payload["payment_amount"], 200)
        self.assertEqual(payload["notes"]["payment_intent"], "PI-QR-0001")

    def test_resolve_qr_image_url_uses_final_image_redirect_url(self):
        response = SimpleNamespace(
            url="https://api.razorpay.com/v1/l/qrcode/qr_123",
            headers={"Content-Type": "image/png"},
            raise_for_status=lambda: None,
            close=lambda: None,
        )

        with patch("payment_orchestrator.provider.razorpay.qr_code.requests.get", return_value=response):
            self.assertEqual(
                resolve_qr_image_url("https://rzp.io/rzp/qr123"),
                "https://api.razorpay.com/v1/l/qrcode/qr_123",
            )

    def test_resolve_qr_image_url_keeps_original_when_response_is_not_image(self):
        response = SimpleNamespace(
            url="https://rzp.io/rzp/qr123",
            headers={"Content-Type": "text/html"},
            raise_for_status=lambda: None,
            close=lambda: None,
        )

        with patch("payment_orchestrator.provider.razorpay.qr_code.requests.get", return_value=response):
            self.assertEqual(resolve_qr_image_url("https://rzp.io/rzp/qr123"), "https://rzp.io/rzp/qr123")
