from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from payment_orchestrator import logic


def intent(**overrides):
    values = dict(name="PI-1", reference_doctype="Patient Encounter",
                  reference_name="ENC-1", gateway="Razorpay",
                  provider_payment_id="pay_1", paid_on=None, amount_paid=1,
                  amount_requested=1, payment_mode="Payment Link")
    values.update(overrides)
    return SimpleNamespace(**values)


class EncounterPaymentDedupTests(TestCase):
    def test_identity_uses_transaction_not_callback_or_intent(self):
        first = logic._encounter_payment_row_name(intent())
        self.assertEqual(first, logic._encounter_payment_row_name(intent(name="PI-2")))
        for changes in ({"reference_name": "ENC-2"}, {"gateway": "Pine Labs"},
                        {"provider_payment_id": "pay_2"}):
            self.assertNotEqual(first, logic._encounter_payment_row_name(intent(**changes)))

    def test_existing_legacy_row_is_reused_from_current_read(self):
        row = SimpleNamespace(name="legacy-row", mmp_payment_intent="PI-1")
        stale = SimpleNamespace(name="ENC-1", enc_multi_payments=[])
        current = SimpleNamespace(name="ENC-1", enc_multi_payments=[row])
        fake = MagicMock()
        fake.get_doc.side_effect = lambda *a, **kw: current if kw.get("for_update") else stale
        with patch.object(logic, "frappe", fake), patch.object(
            logic, "_provider_reference_no", return_value="pay_1"
        ), patch.object(logic, "_provider_confirmation_url", return_value=None), patch.object(
            logic, "_resolve_mode_of_payment", return_value="Razorpay"
        ), patch.object(logic, "get_settings"), patch.object(
            logic, "_filter_values_for_doctype", side_effect=lambda dt, values: values
        ), patch.object(logic, "nowdate", return_value="2026-12-01"):
            self.assertEqual(logic.sync_encounter_multi_payment_from_intent(intent()), "legacy-row")
        fake.get_doc.assert_called_once_with("Patient Encounter", "ENC-1", for_update=True)
        self.assertEqual(fake.db.set_value.call_args.args[1], "legacy-row")

    def test_duplicate_success_loads_latest_intent(self):
        paid = intent()
        fake = MagicMock()
        fake.get_doc.return_value = paid
        payload = {"payload": {"payment": {"entity": {
            "id": "pay_1", "notes": {"payment_intent": "PI-1"}
        }}}}
        with patch.object(logic, "frappe", fake), patch.object(
            logic, "is_payment_intent_fully_paid", return_value=True
        ), patch.object(logic, "sync_encounter_multi_payment_from_intent") as sync, patch.object(
            logic, "refresh_intent_and_reference"
        ), patch.object(logic, "_publish_payment_completion"), patch.object(
            logic, "update_encounter_status_after_payment"
        ) as transition:
            result = logic.process_provider_payment_success(payload)
        self.assertTrue(result["duplicate"])
        fake.get_doc.assert_called_once_with("Payment Intent", "PI-1", for_update=True)
        sync.assert_called_once_with(paid)
        transition.assert_not_called()
