"""Read-only contract for an agent preparing payment of one booked consultation.

The engine remains the authority for consent and mutations. A context is only a
snapshot: a future payment tool must recheck the visit revision, amount, current
status and explicit consent in its own transaction before contacting a provider.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class VisitSnapshot(BaseModel):
    id: str
    revision: int = Field(ge=1)
    service_id: str
    service_name: str
    doctor: str
    starts_at: datetime
    status: Literal["scheduled", "confirmed", "cancelled"]


class PaymentSnapshot(BaseModel):
    id: str | None
    status: Literal["not_created", "pending", "succeeded", "cancelled"]
    amount_kopecks: int = Field(gt=0, description="Exact booked consultation amount from the server, in minor units.")
    currency: Literal["RUB"]
    mode: Literal["demo"] = "demo"


class PaymentDecision(BaseModel):
    can_offer_payment: bool = Field(description="Whether the agent may ask for payment consent for this snapshot.")
    consent_required: bool
    next_action: Literal["request_consent", "resume_payment", "contact_clinic", "none"]
    reason: Literal["ready", "visit_cancelled", "visit_started", "payment_pending", "already_paid", "payment_cancelled"]


class VisitPaymentContext(BaseModel):
    schema_version: Literal[1] = 1
    clinic_id: str
    visit: VisitSnapshot
    payment: PaymentSnapshot
    decision: PaymentDecision


def build_payment_context(visit: dict, now: datetime) -> VisitPaymentContext:
    """Project an engine-owned visit; never create offers, consent or payments."""
    starts_at = datetime.fromisoformat(visit["starts_at"])
    status = visit["payment_status"]
    if visit["visit_status"] == "cancelled":
        reason = "visit_cancelled"
        next_action = "contact_clinic" if status == "succeeded" else "none"
    elif status == "succeeded":
        reason, next_action = "already_paid", "none"
    elif starts_at <= now:
        reason, next_action = "visit_started", "contact_clinic"
    elif status == "pending":
        reason, next_action = "payment_pending", "resume_payment"
    elif status == "cancelled":
        reason, next_action = "payment_cancelled", "contact_clinic"
    else:
        reason, next_action = "ready", "request_consent"

    return VisitPaymentContext(
        clinic_id=visit["clinic_id"],
        visit=VisitSnapshot(
            id=visit["id"], revision=visit["revision"], service_id=visit["service_id"],
            service_name=visit["service_name"], doctor=visit["doctor"], starts_at=starts_at,
            status=visit["visit_status"],
        ),
        payment=PaymentSnapshot(
            id=visit["payment_id"], status=status, amount_kopecks=visit["amount_kopecks"], currency=visit["currency"],
        ),
        decision=PaymentDecision(
            can_offer_payment=reason == "ready", consent_required=reason == "ready",
            next_action=next_action, reason=reason,
        ),
    )
