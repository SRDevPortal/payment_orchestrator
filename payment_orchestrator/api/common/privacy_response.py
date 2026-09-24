"""Project polling responses only after provider processing and persistence."""
import frappe

_STATUSES = frozenset({
    "created", "issued", "active", "paid", "partially_paid", "captured", "closed",
    "cancelled", "canceled", "expired", "failed", "pending", "processed", "requested", "draft",
    "refund initiated", "refunded", "partially refunded", "partially allocated", "allocated", "unallocated", "success", "completed",
})


def _status(value):
    return value if isinstance(value, str) and value.lower() in _STATUSES else None


def project_payment_response(kind, response):
    # Gate off retains existing contracts. No client-supplied policy override.
    if not frappe.conf.get("privacy_shield_desk_enabled", False):
        return response
    from privacy_shield.policy import current_capabilities
    if current_capabilities().view_full:
        return response
    if kind == "qr_creation":
        # Keep the QR display contract; provider-hosted content needs separate review.
        return {
            "payment_intent": response.get("payment_intent"),
            "gateway": "Razorpay", "payment_mode": "QR Code",
            "qr_code_url": response.get("qr_code_url"),
            "qr_status": _status(response.get("qr_status")),
            "provider_status": _status(response.get("provider_status")),
            "details_restricted": True,
        }
    if kind in ("message_preview", "message_result"):
        from privacy_shield.masking import mask_number
        ok = bool(response.get("ok"))
        return {
            "ok": ok, "payment_intent": response.get("payment_intent"),
            "needs_mobile": bool(response.get("needs_mobile")),
            "mask_mobile": mask_number(response.get("mobile_no")),
            "delivery_status": response.get("delivery_status") if response.get("delivery_status") in ("Sent", "Delivered", "Read", "Failed", "Pending") else None,
            "details_restricted": True,
            "message": ("Message preview is hidden by your privacy permissions." if kind == "message_preview"
                        else "Payment message sent." if ok else "Payment message could not be sent. Please contact accounts."),
        }
    if kind == "refund":
        return {"status": _status(response.get("status")), "amount": response.get("amount"), "details_restricted": True}
    if kind == "dashboard":
        summary = response.get("summary") or {}
        safe_summary = {key: summary[key] for key in ("total_requested", "total_paid", "total_refunded", "total_allocated", "total_unallocated", "currency") if key in summary}
        rows = []
        for row in response.get("intents") or []:
            safe = {key: row[key] for key in ("name", "amount_requested", "amount_paid", "amount_refunded", "amount_allocated", "amount_unallocated", "currency", "modified") if key in row}
            for key in ("status", "payment_status", "allocation_status", "refund_status"):
                safe[key] = _status(row.get(key))
            provider_status = str(row.get("payment_status") or "").lower()
            if safe["payment_status"] is None and any(word in provider_status for word in ("cancel", "expired", "failed", "invalid", "declined", "error")):
                safe["payment_status"] = "failed"
            for key, allowed in {"gateway": ("Razorpay", "Pine Labs"), "payment_mode": ("Payment Link", "QR Code", "POS"), "request_type": ("Advance", "Against Invoice")}.items():
                safe[key] = row.get(key) if row.get(key) in allowed else None
            safe["details_restricted"] = True
            rows.append(safe)
        return {"has_history": bool(response.get("has_history")), "summary": safe_summary, "intents": rows, "details_restricted": True}
    if kind == "intent":
        # Match the watcher's failure precedence without returning provider prose.
        reason = str(response.get("pos_failure_reason") or response.get("payment_status")
                     or response.get("pos_request_status") or "").lower()
        failed = any(word in reason for word in ("cancel", "expired", "failed", "invalid", "declined", "error"))
        return {
            "name": response.get("name"),
            "status": _status(response.get("status")),
            "payment_status": _status(response.get("payment_status")),
            "pos_request_status": _status(response.get("pos_request_status")),
            "pos_failure_reason": "Payment failed. Please retry or contact accounts." if failed else None,
            "amount_paid": response.get("amount_paid") or 0,
            "gateway": response.get("gateway") if response.get("gateway") in ("Pine Labs", "Razorpay") else None,
            "payment_mode": response.get("payment_mode") if response.get("payment_mode") in ("Payment Link", "QR Code", "POS") else None,
            "has_provider_link": bool(response.get("provider_link_id")),
            "has_provider_qr": bool(response.get("provider_qr_id")),
            "has_provider_pos_request": bool(response.get("provider_pos_request_id")),
        }
    if kind == "razorpay":
        # Customer, notes, descriptions, URLs and unknown future keys are omitted.
        return {"status": _status(response.get("status"))}
    if kind == "pinelabs_link":
        result = response.get("result")
        projected_result = None
        if isinstance(result, dict):
            projected_result = {key: result[key] for key in
                                ("payment_intent", "payment_entry", "duplicate", "ignored", "allocated_amount")
                                if key in result}
            if "status" in result:
                projected_result["status"] = _status(result["status"])
        return {
            "gateway": "Pine Labs",
            "payment_intent": response.get("payment_intent"),
            "provider_status": _status(response.get("provider_status")),
            "processed": bool(response.get("processed")),
            "result": projected_result,
        }
    if kind == "pinelabs_pos":
        failed = bool(response.get("failed"))
        return {
            "payment_intent": response.get("payment_intent"),
            "gateway": "Pine Labs", "payment_mode": "POS",
            "pos_request_status": _status(response.get("pos_request_status")),
            "status": _status(response.get("status")),
            "failed": failed,
            "failure_message": "The terminal payment failed. Please retry or contact accounts." if failed else None,
        }
    raise ValueError("Unsupported payment response kind")
