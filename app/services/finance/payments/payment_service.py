"""
Payment Service.

Handles payment intent creation and processing for Paystack integration.
"""

import enum
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from datetime import UTC  # type: ignore
except ImportError:  # pragma: no cover
    UTC = timezone.utc

from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.domain_settings import SettingDomain
from app.models.finance.ar.customer import Customer
from app.models.finance.ar.customer_payment import PaymentMethod
from app.models.finance.ar.invoice import Invoice, InvoiceStatus
from app.models.finance.payments.payment_intent import (
    PaymentDirection,
    PaymentIntent,
    PaymentIntentStatus,
)
from app.models.finance.payments.transfer_batch import (
    TransferBatchItem,
    TransferBatchItemStatus,
    TransferBatchStatus,
)
from app.metrics import observe_transfer_unresolved
from app.services.common import coerce_uuid
from app.services.common.db_clash import is_db_clash
from app.services.finance.payments.paystack_client import (
    PaystackClient,
    PaystackConfig,
    PaystackError,
    PaystackUnreachable,
    is_clear_refusal,
    is_transfer_not_found,
)
from app.services.finance.platform.org_context import org_context_service
from app.services.settings_spec import resolve_value

logger = logging.getLogger(__name__)


TRANSFER_POLL_MIN_AGE = timedelta(minutes=2)
"""How old an in-flight transfer must be before the reconciler will poll it.

Paystack webhooks normally land within seconds; anything older than this has
plausibly lost its webhook.
"""

TRANSFER_POLL_MAX_ATTEMPTS = 10

# An outgoing transfer's reported amount may differ from what was sent by up to
# this many kobo (the provider may include small adjustments). One value for the
# notice handler and for every other place that compares the provider's amount.
OUTBOUND_AMOUNT_TOLERANCE_KOBO = 5
"""Circuit breaker. After this many failed poll attempts the fast poller stops
asking. At the scheduled cadence of one pass every two minutes that is roughly
twenty minutes of retrying.

Spending the budget is NOT a verdict. It ends the fast loop and nothing more:
what the intent becomes then depends on whether Paystack ever answered — see
:meth:`PaymentService._record_transfer_poll_failure`.

This lived in ``app.tasks.expense`` while the worker still made the decision
itself; it belongs with the owner of the column that decision writes.
"""

_PAYSTACK_IN_FLIGHT_STATUSES = frozenset({"pending", "otp", "processing", "receipt"})
"""Paystack transfer statuses that genuinely mean "still moving".

Enumerated rather than assumed. Everything Paystack's transfer API documents is
either terminal (``success``/``failed``/``reversed``, handled above) or one of
these; a status outside BOTH sets is a word this system has never seen, and the
honest thing to do with it is admit we do not know what it means rather than
guess the reassuring interpretation.
"""

INDETERMINATE_RECHECK_INTERVAL = timedelta(hours=1)
"""How long an INDETERMINATE intent rests between slow-reconciler attempts.

The fast poller runs every two minutes because a webhook is merely late. An
INDETERMINATE intent is a different animal: the fast loop already exhausted
itself against it, so re-asking at that cadence is just load. It is re-asked
hourly, forever, because the money is real and no amount of elapsed time turns
"we do not know" into "it did not happen".
"""

TRANSFER_UNRESOLVED_ALERT_HOURS_DEFAULT = 6
TRANSFER_NOT_FOUND_AFTER_MINUTES_DEFAULT = 60
"""Fallback for ``paystack_transfer_unresolved_alert_hours`` (see the spec in
``app.services.settings_spec`` for why six). Duplicated as a constant only so
the reconciler still has a documented threshold if the settings row and the
spec are both unreachable; the spec default is the real answer."""


_RESTART = object()
"""Marker: an earlier attempt was settled, so the caller starts over under a fresh lock."""


class TransferPollOutcome(str, enum.Enum):
    """What one reconciliation pass concluded about one transfer intent."""

    COMPLETED = "completed"
    FAILED = "failed"
    STILL_PENDING = "still_pending"
    ABANDONED = "abandoned"
    ERRORED = "errored"
    SKIPPED = "skipped"
    #: The fast loop gave up without ever getting an answer out of Paystack.
    #: Distinct from ABANDONED, which is reserved for the case where Paystack
    #: DID answer and the answer was a refusal.
    INDETERMINATE = "indeterminate"
    #: The slow reconciler asked again and still could not observe an outcome.
    STILL_UNRESOLVED = "still_unresolved"
    #: Paystack said the money moved and came back.
    REVERSED = "reversed"


class _PostingRefused(Exception):
    """A ledger posting was refused; the savepoint around it is undone."""


class TransferOutcomeUnknown(Exception):
    """Initiation neither confirmed started nor confirmed refused.

    Raised out of :meth:`PaymentService.initiate_expense_transfer` when the
    request left this process and Paystack never told us what became of it.
    The intent is INDETERMINATE by the time this is raised, and the caller's
    only correct response is to STOP — not to retry, not to report a failure.
    """

    def __init__(self, intent_id: UUID, reason: str):
        super().__init__(reason)
        self.intent_id = intent_id
        self.reason = reason


def is_unobserved(error: BaseException) -> bool:
    """Whether this exception leaves the transfer's outcome unknown.

    Inverted on purpose. The question is not "is this a non-observation?" but
    "did Paystack actually answer?", and only one exception type can say yes: a
    ``PaystackError`` that is not a ``PaystackUnreachable`` — a parsed
    ``status: false`` body or a 4xx refusal.

    Everything else — a timeout, a 5xx, a bug in our own posting code, an
    exception type that does not exist yet — is unobserved. Getting the default
    the other way round is exactly the defect ADR-0007 fixes: the safe answer
    must be the one you fall into, not the one you remember to write.
    """
    if isinstance(error, PaystackUnreachable):
        return True
    return not isinstance(error, PaystackError)


def _masked_account_number(account_number: str) -> str:
    suffix = account_number[-4:]
    return f"{'*' * max(2, len(account_number) - len(suffix))}{suffix}"


@dataclass(frozen=True)
class TransferPollResult:
    """Result of reconciling one transfer intent.

    Returned instead of leaving the caller to read ``intent.status`` back:
    a scheduled worker that reads the status column to decide what happened is
    one refactor away from writing it.
    """

    intent_id: UUID
    outcome: TransferPollOutcome
    poll_count: int
    error: str | None = None


RESET_MESSAGES = {
    "abandoned": "Attempt closed. A new payment can be started.",
    "completed": "Payout confirmed as completed.",
    "failed": "Payout confirmed as failed. A new payment can be started.",
    "reversed": "Payout returned. The claim is approved again.",
    "not_received": "The provider never received it. A new payment can be started.",
    "reversal_posted": "The reversal entries were posted.",
}


@dataclass(frozen=True)
class ResetResult:
    """What a check of a claim's payout did."""

    intent: PaymentIntent
    action: str

    @property
    def message(self) -> str:
        return RESET_MESSAGES.get(self.action, "Payout checked.")


class PaymentService:
    """
    Service for payment operations.

    Manages payment intent lifecycle from creation through completion.
    """

    def __init__(self, db: Session, organization_id: UUID):
        self.db = db
        self.organization_id = coerce_uuid(organization_id)

    def _commit_and_refresh(self, intent: PaymentIntent) -> None:
        self.db.commit()
        self.db.refresh(intent)

    # ------------------------------------------------------------------
    # Lock order for expense payouts: claim row, then intent row, then the
    # approver row. Every path that can start, settle or reopen a payout
    # takes them in that order, so two of them can wait on each other only in
    # one direction. The claim is the parent: it is the one row every payout
    # attempt for a claim has in common, so holding it is what makes "is
    # there already a live payout for this claim?" a question with one answer.
    # ------------------------------------------------------------------

    def _lock_expense_claim(self, claim_id: UUID) -> Any:
        """Lock one of this organization's claims and read it fresh.

        ``populate_existing`` matters as much as the lock: sessions here keep
        loaded rows after commit, so without it a claim read before the wait
        would still show the state from before the wait.
        """
        from app.models.expense.expense_claim import ExpenseClaim

        return self.db.scalar(
            select(ExpenseClaim)
            .where(
                ExpenseClaim.claim_id == coerce_uuid(claim_id),
                ExpenseClaim.organization_id == self.organization_id,
            )
            .with_for_update(nowait=False)
            .execution_options(populate_existing=True)
        )

    def _lock_claim_row(self, source_type: str | None, source_id: UUID | None) -> None:
        """Take the claim row lock for an expense intent's source, without reading it.

        Selects the key only, so nothing in the identity map is replaced.
        Re-locking a row this transaction already holds is a no-op.
        """
        from app.models.expense.expense_claim import ExpenseClaim

        if source_type != "EXPENSE_CLAIM" or source_id is None:
            return
        self.db.execute(
            select(ExpenseClaim.claim_id)
            .where(
                ExpenseClaim.claim_id == source_id,
                ExpenseClaim.organization_id == self.organization_id,
            )
            .with_for_update(nowait=False)
        ).first()

    def _find_expense_intent(
        self,
        claim_id: UUID,
        statuses: list[PaymentIntentStatus],
        *,
        exclude_intent_id: UUID | None = None,
    ) -> PaymentIntent | None:
        """Newest outbound intent of a claim in one of ``statuses``, read fresh."""
        stmt = select(PaymentIntent).where(
            PaymentIntent.organization_id == self.organization_id,
            PaymentIntent.direction == PaymentDirection.OUTBOUND,
            PaymentIntent.source_type == "EXPENSE_CLAIM",
            PaymentIntent.source_id == claim_id,
            PaymentIntent.status.in_(statuses),
        )
        if exclude_intent_id is not None:
            stmt = stmt.where(PaymentIntent.intent_id != exclude_intent_id)
        return self.db.scalar(
            stmt.order_by(PaymentIntent.created_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def get_intent_by_reference(
        db: Session,
        reference: str,
        organization_id: UUID | None = None,
    ) -> PaymentIntent | None:
        """Get a payment intent by reference (optionally scoped to org)."""
        stmt = select(PaymentIntent).where(
            PaymentIntent.paystack_reference == reference
        )
        if organization_id is not None:
            stmt = stmt.where(
                PaymentIntent.organization_id == coerce_uuid(organization_id)
            )
        return db.scalar(stmt)

    def create_invoice_payment_intent(
        self,
        invoice_id: UUID,
        callback_url: str,
        paystack_config: PaystackConfig,
        metadata: dict[str, Any] | None = None,
    ) -> PaymentIntent:
        """
        Create a payment intent for an invoice.

        Args:
            invoice_id: The invoice to pay
            callback_url: URL to redirect after payment
            paystack_config: Paystack credentials
            metadata: Optional additional metadata

        Returns:
            PaymentIntent with authorization URL

        Raises:
            HTTPException: If invoice is not valid for payment
        """
        inv_id = coerce_uuid(invoice_id)

        # Serialize first attempts for this invoice until the pending intent
        # commits. A concurrent request then sees that intent before it can
        # mint another Paystack reference.
        invoice = self.db.scalar(
            select(Invoice)
            .where(
                Invoice.invoice_id == inv_id,
                Invoice.organization_id == self.organization_id,
            )
            .with_for_update(of=Invoice)
        )
        if not invoice:
            raise HTTPException(
                status_code=404, detail=f"Invoice {invoice_id} not found"
            )
        if invoice.organization_id != self.organization_id:
            raise HTTPException(status_code=404, detail="Invoice not found")

        # Validate invoice is payable
        payable_statuses = [
            InvoiceStatus.POSTED,
            InvoiceStatus.PARTIALLY_PAID,
            InvoiceStatus.OVERDUE,
        ]
        if invoice.status not in payable_statuses:
            raise HTTPException(
                status_code=400,
                detail=f"Invoice with status '{invoice.status.value}' cannot be paid online",
            )

        if invoice.balance_due <= Decimal("0"):
            raise HTTPException(status_code=400, detail="Invoice is already fully paid")

        # An active invoice intent cannot be replaced just because its local
        # deadline passed: the provider may have initialized it or the customer
        # may have paid without our observing the outcome. INDETERMINATE is
        # outbound-only today; any future inbound use must also block retries.
        active_statuses = [PaymentIntentStatus.PENDING, PaymentIntentStatus.PROCESSING]
        existing_intent = self.db.scalar(
            select(PaymentIntent).where(
                PaymentIntent.organization_id == self.organization_id,
                PaymentIntent.source_type == "INVOICE",
                PaymentIntent.source_id == inv_id,
                PaymentIntent.status.in_(active_statuses),
            )
        )
        if existing_intent:
            raise HTTPException(
                status_code=409,
                detail=(
                    "A payment is already in progress for this invoice "
                    f"(status: {existing_intent.status.value}). "
                    "Reconcile or resolve the existing payment before retrying."
                ),
            )

        # Get customer and validate email
        customer = self.db.get(Customer, invoice.customer_id)
        if not customer:
            raise HTTPException(
                status_code=400, detail="Customer not found for invoice"
            )

        # Get email from primary_contact JSONB field
        email = None
        if customer.primary_contact and isinstance(customer.primary_contact, dict):
            email = customer.primary_contact.get("email")

        if not email:
            raise HTTPException(
                status_code=400,
                detail="Customer email is required for online payment. Add email to customer's primary contact.",
            )

        # Generate unique reference
        # Format: INV-{invoice_number}-{short_uuid}
        short_uuid = uuid4().hex[:8]
        reference = f"INV-{invoice.invoice_number}-{short_uuid}"

        # Amount in kobo (Naira * 100) - use round to avoid truncation
        amount_kobo = int(
            (Decimal(invoice.balance_due) * Decimal("100")).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        )

        # Build metadata
        intent_metadata = {
            "invoice_number": invoice.invoice_number,
            "invoice_id": str(inv_id),
            "customer_name": customer.legal_name or customer.trading_name,
            "customer_id": str(customer.customer_id),
        }
        if metadata:
            intent_metadata.update(metadata)

        # Get collection bank account from settings
        collection_bank_account_id = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_collection_bank_account_id",
            organization_id=self.organization_id,
        )
        bank_account_uuid = None
        if collection_bank_account_id:
            try:
                bank_account_uuid = coerce_uuid(collection_bank_account_id)
            except ValueError:
                logger.warning(
                    f"Invalid collection bank account ID: {collection_bank_account_id}"
                )

        # Capture provider inputs while the invoice is loaded and the current
        # transaction is still open. Commit expires ORM attributes, and a
        # later attribute read could reopen a transaction before Paystack.
        currency_code = (
            invoice.currency_code
            or org_context_service.get_functional_currency(
                self.db, self.organization_id
            )
        )

        # Create payment intent
        intent = PaymentIntent(
            intent_id=uuid4(),
            organization_id=self.organization_id,
            paystack_reference=reference,
            amount=invoice.balance_due,
            currency_code=currency_code,
            email=email,
            direction=PaymentDirection.INBOUND,
            bank_account_id=bank_account_uuid,
            source_type="INVOICE",
            source_id=inv_id,
            status=PaymentIntentStatus.PENDING,
            intent_metadata=intent_metadata,
            expires_at=datetime.now(UTC) + timedelta(hours=24),
        )

        # The reference is Paystack's deduplication identity. Persist it before
        # the external call so a lost response or failed settlement still has
        # an intent that can be reconciled by reference.
        self.db.add(intent)
        self.db.flush()
        self.db.commit()

        # Initialize with Paystack
        with PaystackClient(paystack_config) as client:
            result = client.initialize_transaction(
                email=email,
                amount=amount_kobo,
                reference=reference,
                callback_url=callback_url,
                metadata=intent_metadata,
                currency=currency_code,
            )

        intent.paystack_access_code = result.access_code
        intent.authorization_url = result.authorization_url
        self._commit_and_refresh(intent)

        logger.info(
            f"Created payment intent {intent.intent_id} for invoice {invoice.invoice_number}",
            extra={
                "intent_id": str(intent.intent_id),
                "invoice_id": str(inv_id),
                "amount": str(invoice.balance_due),
                "reference": reference,
            },
        )

        return intent

    def verify_payment_by_reference(
        self,
        reference: str,
        paystack_config: PaystackConfig,
    ) -> PaymentIntent:
        """Verify a payment by reference with Paystack and update intent status."""
        intent = PaymentService.get_intent_by_reference(
            self.db, reference, self.organization_id
        )
        if not intent:
            raise HTTPException(status_code=404, detail="Payment not found")

        if intent.status == PaymentIntentStatus.COMPLETED:
            return intent

        try:
            with PaystackClient(paystack_config) as client:
                result = client.verify_transaction(reference)

            if result.status == "success":
                try:
                    self._validate_amount_and_currency(
                        intent=intent,
                        amount_kobo=result.amount,
                        currency=result.currency,
                        context="verify",
                    )
                except ValueError as e:
                    self.mark_payment_failed(
                        intent,
                        str(e),
                        gateway_response={
                            "status": result.status,
                            "amount": result.amount,
                            "currency": result.currency,
                            "reference": result.reference,
                        },
                    )
                    self._commit_and_refresh(intent)
                    raise HTTPException(status_code=400, detail=str(e))

                if result.paid_at:
                    try:
                        paid_at = datetime.fromisoformat(
                            result.paid_at.replace("Z", "+00:00")
                        )
                    except ValueError:
                        paid_at = datetime.now(UTC)
                else:
                    paid_at = datetime.now(UTC)

                self.process_successful_payment(
                    intent=intent,
                    transaction_id=result.transaction_id,
                    paid_at=paid_at,
                    gateway_response={
                        "status": result.status,
                        "gateway_response": result.gateway_response,
                        "channel": result.channel,
                    },
                    channel=result.channel,
                )

            elif result.status == "failed":
                self.mark_payment_failed(
                    intent,
                    result.gateway_response or "Payment failed",
                )

            elif result.status == "abandoned":
                self.mark_payment_abandoned(intent)

        except PaystackError:
            raise

        self._commit_and_refresh(intent)
        return intent

    @staticmethod
    def _validate_amount_and_currency(
        intent: PaymentIntent,
        amount_kobo: int,
        currency: str,
        context: str,
    ) -> None:
        """Validate Paystack amount/currency against our intent."""
        expected_amount_kobo = int(
            (Decimal(intent.amount) * Decimal("100")).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        )
        expected_currency = intent.currency_code.upper()
        paystack_currency = (currency or intent.currency_code).upper()

        amount_diff = abs(int(amount_kobo) - expected_amount_kobo)
        if amount_diff > 1:
            logger.error(
                "SECURITY: Amount mismatch in %s! Expected %s kobo, got %s kobo. "
                "Intent: %s, Reference: %s",
                context,
                expected_amount_kobo,
                amount_kobo,
                intent.intent_id,
                intent.paystack_reference,
            )
            raise ValueError(
                f"Amount mismatch: expected {expected_amount_kobo} kobo, "
                f"received {amount_kobo} kobo"
            )

        if paystack_currency != expected_currency:
            logger.error(
                "SECURITY: Currency mismatch in %s! Expected %s, got %s. "
                "Intent: %s, Reference: %s",
                context,
                expected_currency,
                paystack_currency,
                intent.intent_id,
                intent.paystack_reference,
            )
            raise ValueError(
                f"Currency mismatch: expected {expected_currency}, "
                f"received {paystack_currency}"
            )

    def list_pending_transfers(self) -> list[PaymentIntent]:
        """List pending outbound transfers for the organization."""
        return list(
            self.db.scalars(
                select(PaymentIntent)
                .where(
                    PaymentIntent.organization_id == self.organization_id,
                    PaymentIntent.direction == PaymentDirection.OUTBOUND,
                    PaymentIntent.status.in_(
                        [
                            PaymentIntentStatus.PENDING,
                            PaymentIntentStatus.PROCESSING,
                        ]
                    ),
                )
                .order_by(PaymentIntent.created_at.desc())
            ).all()
        )

    def process_successful_payment(
        self,
        intent: PaymentIntent,
        transaction_id: str,
        paid_at: datetime,
        gateway_response: dict[str, Any],
        channel: str = "card",
    ) -> UUID:
        """
        Process a successful payment.

        Creates CustomerPayment, posts it, and updates the invoice.

        Args:
            intent: The payment intent
            transaction_id: Paystack transaction ID
            paid_at: When payment was made
            gateway_response: Full Paystack response
            channel: Payment channel (card, bank, ussd, etc.)

        Returns:
            customer_payment_id

        Raises:
            HTTPException: If processing fails
        """

        # Re-fetch intent with row-level lock to prevent race conditions
        # between webhook and manual verification
        locked_intent = self.db.execute(
            select(PaymentIntent)
            .where(PaymentIntent.intent_id == intent.intent_id)
            .with_for_update(nowait=False)
        ).scalar_one_or_none()

        if not locked_intent:
            raise HTTPException(
                status_code=404,
                detail="Payment intent not found",
            )

        # Check if already processed (idempotency) - using locked row
        if locked_intent.status == PaymentIntentStatus.COMPLETED:
            logger.info(f"Payment intent {locked_intent.intent_id} already completed")
            if locked_intent.customer_payment_id:
                return locked_intent.customer_payment_id
            raise HTTPException(
                status_code=400,
                detail="Payment already processed but customer_payment_id missing",
            )

        # Only process PENDING or PROCESSING intents
        if locked_intent.status not in [
            PaymentIntentStatus.PENDING,
            PaymentIntentStatus.PROCESSING,
        ]:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot process payment with status '{locked_intent.status.value}'",
            )

        # Update status to PROCESSING using the locked intent
        locked_intent.status = PaymentIntentStatus.PROCESSING
        self.db.flush()

        # Use locked_intent from here on
        intent = locked_intent

        # Validate source
        if intent.source_type != "INVOICE":
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported source type: {intent.source_type}",
            )

        invoice = self.db.get(Invoice, intent.source_id)
        if not invoice:
            raise HTTPException(
                status_code=400,
                detail=f"Invoice {intent.source_id} not found",
            )

        customer = self.db.get(Customer, invoice.customer_id)
        if not customer:
            raise HTTPException(
                status_code=400,
                detail="Customer not found",
            )

        # Map Paystack channel to PaymentMethod
        payment_method = self._map_channel_to_method(channel)

        # Create customer payment using the service
        from app.services.finance.ar.customer_payment import (
            CustomerPaymentInput,
            CustomerPaymentService,
            PaymentAllocationInput,
        )

        # We need a user ID for the payment creation
        # Use a system user or the customer's created_by_user_id
        system_user_id = invoice.created_by_user_id

        payment_input = CustomerPaymentInput(
            customer_id=customer.customer_id,
            payment_date=paid_at.date(),
            payment_method=payment_method,
            currency_code=intent.currency_code,
            amount=intent.amount,
            bank_account_id=intent.bank_account_id,  # Paystack settlement account
            reference=intent.paystack_reference,
            description=f"Paystack payment for {invoice.invoice_number}",
            correlation_id=str(intent.intent_id),
            allocations=[
                PaymentAllocationInput(
                    invoice_id=invoice.invoice_id,
                    amount=min(intent.amount, invoice.balance_due),
                )
            ],
        )

        try:
            payment = CustomerPaymentService.create_payment(
                db=self.db,
                organization_id=self.organization_id,
                input=payment_input,
                created_by_user_id=system_user_id,
            )

            # Auto-post if bank account is configured
            if intent.bank_account_id:
                try:
                    CustomerPaymentService.post_payment(
                        db=self.db,
                        organization_id=self.organization_id,
                        payment_id=payment.payment_id,
                        posted_by_user_id=system_user_id,
                        posting_date=paid_at.date(),
                    )
                    logger.info(
                        f"Auto-posted Paystack payment {payment.payment_id} to GL",
                        extra={"payment_id": str(payment.payment_id)},
                    )
                except Exception as post_error:
                    # Log but don't fail - payment is still recorded
                    logger.warning(
                        f"Failed to auto-post payment {payment.payment_id}: {post_error}",
                        extra={
                            "payment_id": str(payment.payment_id),
                            "error": str(post_error),
                        },
                    )
            else:
                logger.info(
                    f"Paystack payment {payment.payment_id} created but not posted - "
                    "no settlement bank account configured",
                )

            # Update intent
            intent.status = PaymentIntentStatus.COMPLETED
            intent.customer_payment_id = payment.payment_id
            intent.paystack_transaction_id = transaction_id
            intent.paid_at = paid_at
            intent.gateway_response = gateway_response

            self.db.flush()

            logger.info(
                f"Processed payment {payment.payment_id} for intent {intent.intent_id}",
                extra={
                    "payment_id": str(payment.payment_id),
                    "intent_id": str(intent.intent_id),
                    "invoice_id": str(invoice.invoice_id),
                    "amount": str(intent.amount),
                },
            )

            return payment.payment_id

        except Exception as e:
            logger.exception(f"Failed to process payment for intent {intent.intent_id}")
            intent.status = PaymentIntentStatus.FAILED
            intent.gateway_response = {
                "error": str(e),
                "original_response": gateway_response,
            }
            self.db.flush()
            raise

    def mark_payment_failed(
        self,
        intent: PaymentIntent,
        error_message: str,
        gateway_response: dict[str, Any] | None = None,
    ) -> None:
        """
        Mark a payment intent as failed.

        Args:
            intent: The payment intent
            error_message: Error description
            gateway_response: Optional Paystack response
        """
        intent.status = PaymentIntentStatus.FAILED
        intent.gateway_response = {
            "error": error_message,
            **(gateway_response or {}),
        }
        self.db.flush()

        logger.warning(
            f"Payment intent {intent.intent_id} failed: {error_message}",
            extra={
                "intent_id": str(intent.intent_id),
                "error": error_message,
            },
        )

    def mark_payment_abandoned(self, intent: PaymentIntent) -> None:
        """Mark a payment intent as abandoned (user didn't complete)."""
        intent.status = PaymentIntentStatus.ABANDONED
        self.db.flush()

        logger.info(f"Payment intent {intent.intent_id} abandoned")

    def get_intent_by_id(self, intent_id: UUID) -> PaymentIntent | None:
        """Get a payment intent by ID."""
        intent = self.db.get(PaymentIntent, coerce_uuid(intent_id))
        if intent and intent.organization_id != self.organization_id:
            return None
        return intent

    def reset_expense_payment_intent(
        self,
        expense_claim_id: UUID,
        reason: str | None = None,
        force: bool = False,
        paystack_config: PaystackConfig | None = None,
    ) -> ResetResult:
        """Check a claim's payout with the provider, then act on the answer.

        Picks the live intent first (INDETERMINATE, PROCESSING, PENDING), else
        the completed one that paid the claim, else the newest, and:

        * PENDING and never sent, or FAILED/EXPIRED/ABANDONED: ABANDONED;
        * PROCESSING / INDETERMINATE: ask the provider and apply its answer;
        * COMPLETED: ask; returned or failed money is reversed;
        * REVERSED with an unposted reversal: post it.

        Returns normally whenever something was changed. Raises 409, with
        nothing changed, when the provider's answer does not settle it.
        ``force`` is accepted for old callers and changes nothing.
        """
        from app.models.expense.expense_claim import ExpenseClaimStatus

        claim_id = coerce_uuid(expense_claim_id)

        # Claim row first, read fresh, so a payout that is starting or
        # settling in another request is seen rather than raced.
        claim = self._lock_expense_claim(claim_id)
        if not claim:
            raise HTTPException(
                status_code=404,
                detail=f"Expense claim {expense_claim_id} not found",
            )
        if claim.status not in (ExpenseClaimStatus.APPROVED, ExpenseClaimStatus.PAID):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Can only check the payout of claims in APPROVED or PAID "
                    f"state. Current status: {claim.status.value}"
                ),
            )

        intents = list(
            self.db.scalars(
                select(PaymentIntent)
                .where(
                    PaymentIntent.organization_id == self.organization_id,
                    PaymentIntent.direction == PaymentDirection.OUTBOUND,
                    PaymentIntent.source_type == "EXPENSE_CLAIM",
                    PaymentIntent.source_id == claim_id,
                )
                .order_by(PaymentIntent.created_at.desc())
                .with_for_update(nowait=False)
                .execution_options(populate_existing=True)
            ).all()
        )
        if not intents:
            raise HTTPException(
                status_code=404,
                detail="No payment intent found for this expense claim",
            )
        intent = self._pick_intent_to_check(intents, claim)
        now = datetime.now(UTC)
        status = intent.status

        if status == PaymentIntentStatus.REVERSED:
            if (intent.gateway_response or {}).get("reversal_posting_pending"):
                if self.retry_unposted_reversal(intent.intent_id, now):
                    return ResetResult(intent, "reversal_posted")
                raise HTTPException(
                    status_code=409,
                    detail="The reversal could not be posted yet.",
                )
            raise HTTPException(
                status_code=409, detail="This payout was returned. Nothing to check."
            )

        if status in (
            PaymentIntentStatus.FAILED,
            PaymentIntentStatus.EXPIRED,
            PaymentIntentStatus.ABANDONED,
        ) or (status == PaymentIntentStatus.PENDING and not intent.transfer_code):
            self._abandon(intent, reason, now)
            return ResetResult(intent, "abandoned")

        if paystack_config is None:
            raise HTTPException(
                status_code=503, detail="Paystack transfer configuration is unavailable"
            )

        if status == PaymentIntentStatus.COMPLETED:
            try:
                with PaystackClient(paystack_config) as client:
                    verified = client.verify_transfer(intent.paystack_reference)
            except Exception as exc:  # noqa: BLE001 - nothing changes
                raise HTTPException(
                    status_code=409,
                    detail="The provider could not confirm this payout yet.",
                ) from exc
            answer = str(verified.status).lower()
            if answer in ("reversed", "failed"):
                self.process_transfer_reversal(
                    intent,
                    reversed_at=now,
                    gateway_response={"checked": True, "transfer_status": answer},
                    reason=verified.reason,
                )
                return ResetResult(intent, "reversed")
            raise HTTPException(
                status_code=409, detail="The provider confirms this payout."
            )

        # PROCESSING, INDETERMINATE, or PENDING that already has a code.
        if status == PaymentIntentStatus.PENDING:
            intent.status = PaymentIntentStatus.PROCESSING
            self.db.flush()
        before = intent.status
        try:
            self.poll_transfer_status(intent, paystack_config)
        except Exception as exc:  # noqa: BLE001 - classified below
            if is_db_clash(exc):
                raise
            if self._never_received(intent, exc, now):
                self._record_failed(
                    intent,
                    error_message="Transfer was not received by the provider",
                    gateway_response={"not_received": True},
                )
                return ResetResult(intent, "not_received")
            raise HTTPException(
                status_code=409,
                detail="The provider could not confirm this payout yet.",
            ) from exc
        if intent.status != before:
            return ResetResult(intent, intent.status.value.lower())
        raise HTTPException(
            status_code=409, detail="The provider has not settled this payout yet."
        )

    def _pick_intent_to_check(
        self, intents: list[PaymentIntent], claim: Any
    ) -> PaymentIntent:
        """The live intent, else the one that paid the claim, else the newest."""
        for wanted in (
            PaymentIntentStatus.INDETERMINATE,
            PaymentIntentStatus.PROCESSING,
            PaymentIntentStatus.PENDING,
        ):
            for candidate in intents:
                if candidate.status == wanted:
                    return candidate
        for candidate in intents:
            if (
                candidate.status == PaymentIntentStatus.COMPLETED
                and claim.payment_reference == candidate.paystack_reference
            ):
                return candidate
        for candidate in intents:
            if candidate.status == PaymentIntentStatus.REVERSED and (
                candidate.gateway_response or {}
            ).get("reversal_posting_pending"):
                return candidate
        return intents[0]

    def _abandon(
        self, intent: PaymentIntent, reason: str | None, now: datetime
    ) -> None:
        intent.status = PaymentIntentStatus.ABANDONED
        intent.expires_at = now
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            "manual_revert": True,
            "revert_reason": reason or "manual_retry_request",
            "reverted_at": now.isoformat(),
        }
        self.db.flush()
        logger.info("Closed expense payment intent %s", intent.intent_id)

    @staticmethod
    def _map_channel_to_method(channel: str) -> PaymentMethod:
        """Map Paystack channel to AR PaymentMethod."""
        channel_map = {
            "card": PaymentMethod.CARD,
            "bank": PaymentMethod.BANK_TRANSFER,
            "ussd": PaymentMethod.MOBILE_MONEY,
            "mobile_money": PaymentMethod.MOBILE_MONEY,
            "bank_transfer": PaymentMethod.BANK_TRANSFER,
            "qr": PaymentMethod.MOBILE_MONEY,
        }
        return channel_map.get(channel.lower(), PaymentMethod.CARD)

    # =========================================================================
    # Expense Reimbursement (Outbound Transfer) Methods
    # =========================================================================

    def _gate_earlier_attempts(
        self, claim_id: UUID, paystack_config: PaystackConfig
    ) -> Any:
        """Ask the provider about every closed earlier attempt of a claim.

        Returns None when each was failed or never received (go on), an intent
        when one turned out to be in flight (return that instead), or the
        restart marker after a returned payout was applied. Raises 409 when an
        attempt succeeded or cannot be confirmed. Runs under the claim lock.
        """
        earlier = list(
            self.db.scalars(
                select(PaymentIntent)
                .where(
                    PaymentIntent.organization_id == self.organization_id,
                    PaymentIntent.direction == PaymentDirection.OUTBOUND,
                    PaymentIntent.source_type == "EXPENSE_CLAIM",
                    PaymentIntent.source_id == claim_id,
                    PaymentIntent.status.in_(
                        [
                            PaymentIntentStatus.FAILED,
                            PaymentIntentStatus.EXPIRED,
                            PaymentIntentStatus.ABANDONED,
                        ]
                    ),
                )
                .order_by(PaymentIntent.created_at.asc())
                .execution_options(populate_existing=True)
            ).all()
        )
        restart = False
        for old in earlier:
            try:
                with PaystackClient(paystack_config) as client:
                    verified = client.verify_transfer(old.paystack_reference)
            except Exception as exc:  # noqa: BLE001 - only a clear not-found passes
                if is_transfer_not_found(exc) and not old.transfer_code:
                    continue
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "An earlier payout attempt for this claim could not be "
                        "confirmed with the provider yet. Try again shortly."
                    ),
                ) from exc
            status = str(verified.status).lower()
            now = datetime.now(UTC)
            evidence = {"checked_before_new_attempt": True, "transfer_status": status}
            if status == "failed":
                continue
            if status == "success":
                if verified.transfer_code and not old.transfer_code:
                    old.transfer_code = verified.transfer_code
                self.process_successful_transfer(
                    old,
                    now,
                    evidence,
                    fee_kobo=verified.fee,
                    provider_amount_kobo=verified.amount,
                    provider_currency=verified.currency,
                )
                self.db.commit()
                raise HTTPException(
                    status_code=409,
                    detail="This claim already has a completed payout.",
                )
            if status == "reversed":
                self.process_transfer_reversal(
                    old, now, evidence, reason=verified.reason
                )
                self.db.commit()
                restart = True
                continue
            if status in _PAYSTACK_IN_FLIGHT_STATUSES:
                old.status = PaymentIntentStatus.PROCESSING
                old.unresolved_since = None
                if verified.transfer_code and not old.transfer_code:
                    old.transfer_code = verified.transfer_code
                self.db.flush()
                self._commit_and_refresh(old)
                return old
            logger.error(
                "Earlier payout attempt %s for claim %s has provider status %r, "
                "which is not settled; a new payout is refused",
                old.intent_id,
                claim_id,
                status,
                extra={
                    "intent_id": str(old.intent_id),
                    "organization_id": str(self.organization_id),
                },
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "An earlier payout attempt for this claim has provider "
                    f"status '{status[:40]}', which is not settled yet."
                ),
            )
        return _RESTART if restart else None

    def create_expense_payment_intent(
        self,
        expense_claim_id: UUID,
        paystack_config: PaystackConfig,
        recipient_bank_code: str | None = None,
        recipient_account_number: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PaymentIntent:
        """
        Create a payment intent for expense reimbursement via Paystack Transfer.

        Args:
            expense_claim_id: The expense claim to reimburse
            paystack_config: Paystack credentials
            recipient_bank_code: Employee's bank code (extracted from claim if omitted)
            recipient_account_number: Employee's bank account number (extracted from claim if omitted)
            metadata: Optional additional metadata

        Returns:
            PaymentIntent with transfer details

        Raises:
            HTTPException: If expense claim is not valid for payment
        """
        from app.models.expense.expense_claim import ExpenseClaimStatus

        claim_id = coerce_uuid(expense_claim_id)
        should_commit = False

        # First step, before any decision: take the claim row lock and read the
        # claim fresh. Every lookup below runs under it, so two requests for
        # the same claim cannot both conclude that no payout exists yet.
        claim = self._lock_expense_claim(claim_id)
        if not claim:
            raise HTTPException(
                status_code=404, detail=f"Expense claim {expense_claim_id} not found"
            )

        # An unresolved payout blocks a new one, unconditionally and before
        # anything else. An INDETERMINATE intent is precisely the one that
        # must never be expired away: its money may already have left
        # (ADR-0007).
        unresolved_intent = self._find_expense_intent(
            claim_id, [PaymentIntentStatus.INDETERMINATE]
        )
        if unresolved_intent:
            raise HTTPException(
                status_code=409,
                detail=(
                    "A previous payout for this claim has an unknown outcome "
                    f"(intent {unresolved_intent.intent_id}). It must be "
                    "resolved against Paystack before another payout can be "
                    "created."
                ),
            )

        # A completed payout is final for the claim.
        completed_intent = self._find_expense_intent(
            claim_id, [PaymentIntentStatus.COMPLETED]
        )
        if completed_intent:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This claim already has a completed payout "
                    f"(intent {completed_intent.intent_id})."
                ),
            )

        # A PROCESSING intent has been sent to the provider: money may be in
        # flight whatever its expires_at says, so it is returned, never
        # expired into permission for another payout.
        processing_intent = self._find_expense_intent(
            claim_id, [PaymentIntentStatus.PROCESSING]
        )
        if processing_intent:
            logger.info(
                f"Returning existing payment intent {processing_intent.intent_id} for claim {claim_id}"
            )
            return processing_intent

        # Only a PENDING intent that was never sent may expire.
        existing_intent = self._find_expense_intent(
            claim_id, [PaymentIntentStatus.PENDING]
        )
        if existing_intent:
            expires_at = existing_intent.expires_at
            if (
                expires_at
                and expires_at <= datetime.now(UTC)
                and existing_intent.transfer_code is None
            ):
                # Mark as expired and allow new intent
                existing_intent.status = PaymentIntentStatus.EXPIRED
                self.db.flush()
                should_commit = True
                logger.info(
                    f"Expired stale payment intent {existing_intent.intent_id} for claim {claim_id}"
                )
            else:
                # Return existing active intent
                logger.info(
                    f"Returning existing payment intent {existing_intent.intent_id} for claim {claim_id}"
                )
                return existing_intent

        # A returned payout whose reversal has not posted yet blocks a new one.
        if claim.reimbursement_journal_id and self._find_expense_intent(
            claim_id, [PaymentIntentStatus.REVERSED]
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "The reversal of an earlier payout for this claim has not "
                    "been posted yet."
                ),
            )

        # A new reference is made only after the provider has denied every
        # earlier attempt for this claim.
        gated = self._gate_earlier_attempts(claim_id, paystack_config)
        if gated is _RESTART:
            return self.create_expense_payment_intent(
                expense_claim_id,
                paystack_config,
                recipient_bank_code,
                recipient_account_number,
                metadata,
            )
        if gated is not None:
            return cast(PaymentIntent, gated)

        # Verify transfers are enabled
        transfers_enabled = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_transfers_enabled",
            organization_id=self.organization_id,
        )
        if not transfers_enabled:
            raise HTTPException(
                status_code=400,
                detail="Paystack transfers are not enabled",
            )

        # Validate claim is approved and ready for payment
        if claim.status != ExpenseClaimStatus.APPROVED:
            raise HTTPException(
                status_code=400,
                detail=f"Expense claim with status '{claim.status.value}' cannot be paid",
            )

        if claim.net_payable_amount is None or claim.net_payable_amount <= Decimal("0"):
            raise HTTPException(
                status_code=400, detail="No amount payable for this claim"
            )

        # Extract bank details from the immutable claim snapshot when the Sub
        # destination contract is present. Only the payment owner decrypts the
        # account number; callers and normal claim projections receive last4.
        destination_is_encrypted = bool(
            getattr(claim, "recipient_account_number_encrypted", None)
        )
        if destination_is_encrypted and (
            recipient_bank_code is not None or recipient_account_number is not None
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Verified per-expense payment details are locked and cannot "
                    "be replaced during payment."
                ),
            )
        if destination_is_encrypted:
            from app.services.integration_config import decrypt_credential

            recipient_bank_code = claim.recipient_bank_code
            recipient_account_number = decrypt_credential(
                claim.recipient_account_number_encrypted,
                self.db,
            )

        # Legacy/manual claims continue to use their existing snapshot fields.
        if not recipient_bank_code:
            recipient_bank_code = claim.recipient_bank_code
        if not recipient_account_number:
            recipient_account_number = claim.recipient_account_number
        if not recipient_bank_code or not recipient_account_number:
            raise HTTPException(
                status_code=400,
                detail="Expense claim is missing bank details",
            )

        # Get employee for recipient details
        from app.models.people.hr.employee import Employee

        employee = self.db.get(Employee, claim.employee_id)
        if not employee:
            raise HTTPException(
                status_code=400, detail="Employee not found for expense claim"
            )

        email = employee.work_email or employee.personal_email
        if not email:
            raise HTTPException(
                status_code=400,
                detail="Employee email is required for transfer notification",
            )

        # Get transfer bank account from settings (source of funds)
        transfer_bank_account_id = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_transfer_bank_account_id",
            organization_id=self.organization_id,
        )
        bank_account_uuid = None
        if transfer_bank_account_id:
            try:
                bank_account_uuid = coerce_uuid(transfer_bank_account_id)
            except ValueError:
                logger.warning(
                    f"Invalid transfer bank account ID: {transfer_bank_account_id}"
                )

        # Generate unique reference
        short_uuid = uuid4().hex[:8]
        safe_number = re.sub(r"[^A-Za-z0-9_=-]", "-", str(claim.claim_number))
        reference = f"EXP-{safe_number}-{short_uuid}"

        # Amount in kobo (Naira * 100) - use round to avoid truncation
        int(
            (Decimal(claim.net_payable_amount) * Decimal("100")).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        )

        # Build metadata
        intent_metadata = {
            "claim_number": claim.claim_number,
            "claim_id": str(claim_id),
            "employee_name": employee.full_name,
            "employee_id": str(employee.employee_id),
        }
        if metadata:
            intent_metadata.update(metadata)
        resolved_currency_code = claim.currency_code or (
            org_context_service.get_functional_currency(self.db, self.organization_id)
        )

        # Verify account and create transfer recipient with Paystack
        with PaystackClient(paystack_config) as client:
            # Resolve account to get verified name
            account_info = client.resolve_account(
                account_number=recipient_account_number,
                bank_code=recipient_bank_code,
            )

            # Create transfer recipient
            recipient = client.create_transfer_recipient(
                name=account_info.account_name,
                account_number=recipient_account_number,
                bank_code=recipient_bank_code,
                currency=resolved_currency_code,
                description=f"Expense reimbursement for {employee.full_name}",
                metadata=intent_metadata,
            )

        # Store verified account name on claim for audit trail
        claim.recipient_account_name = account_info.account_name
        self.db.flush()
        should_commit = True

        # Create payment intent
        intent = PaymentIntent(
            intent_id=uuid4(),
            organization_id=self.organization_id,
            paystack_reference=reference,
            amount=claim.net_payable_amount,
            currency_code=resolved_currency_code,
            email=email,
            direction=PaymentDirection.OUTBOUND,
            bank_account_id=bank_account_uuid,
            source_type="EXPENSE_CLAIM",
            source_id=claim_id,
            transfer_recipient_code=recipient.recipient_code,
            recipient_bank_code=recipient_bank_code,
            recipient_account_number=(
                _masked_account_number(recipient_account_number)
                if destination_is_encrypted
                else recipient_account_number
            ),
            recipient_account_name=account_info.account_name,
            status=PaymentIntentStatus.PENDING,
            intent_metadata=intent_metadata,
            expires_at=datetime.now(UTC) + timedelta(hours=24),
        )

        self.db.add(intent)
        self.db.flush()
        should_commit = True

        logger.info(
            f"Created expense payment intent {intent.intent_id} for claim {claim.claim_number}",
            extra={
                "intent_id": str(intent.intent_id),
                "claim_id": str(claim_id),
                "amount": str(claim.net_payable_amount),
                "reference": reference,
                "recipient_code": recipient.recipient_code,
            },
        )

        if should_commit:
            self._commit_and_refresh(intent)
        return intent

    def initiate_expense_transfer(
        self,
        intent: PaymentIntent,
        paystack_config: PaystackConfig,
    ) -> PaymentIntent:
        """
        Initiate the actual Paystack transfer for an expense reimbursement.

        This is called after the payment intent is created and approved.

        Args:
            intent: The payment intent with transfer details
            paystack_config: Paystack credentials

        Returns:
            Updated PaymentIntent with transfer_code

        Raises:
            HTTPException: If transfer initiation fails
        """
        from app.models.expense.expense_claim import ExpenseClaimStatus

        # Lock order is claim, then intent (see `_lock_expense_claim`). The
        # claim is locked first and read fresh, so everything decided below
        # sees what the previous holder of the lock left behind.
        locked_claim = None
        if (
            isinstance(intent, PaymentIntent)
            and intent.organization_id == self.organization_id
            and intent.source_type == "EXPENSE_CLAIM"
            and intent.source_id is not None
        ):
            locked_claim = self._lock_expense_claim(intent.source_id)
        if isinstance(intent, PaymentIntent):
            self.db.refresh(intent, with_for_update=True)
        if intent.organization_id != self.organization_id:
            raise HTTPException(status_code=404, detail="Payment intent not found")
        if intent.direction != PaymentDirection.OUTBOUND:
            raise HTTPException(
                status_code=400,
                detail="Can only initiate transfer for OUTBOUND payments",
            )

        if intent.status != PaymentIntentStatus.PENDING:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot initiate transfer with status '{intent.status.value}'",
            )

        if not intent.transfer_recipient_code:
            raise HTTPException(
                status_code=400,
                detail="Transfer recipient code is missing",
            )

        # Check intent expiration
        if intent.expires_at and intent.expires_at <= datetime.now(UTC):
            raise HTTPException(
                status_code=400,
                detail="Payment intent has expired. Please create a new one.",
            )

        if intent.source_type != "EXPENSE_CLAIM" or intent.source_id is None:
            raise HTTPException(
                status_code=400,
                detail="Expense transfer requires a linked expense claim",
            )

        # Lock the expense claim to prevent concurrent modifications
        # This prevents race conditions where claim is cancelled while transfer is in progress
        if locked_claim is None:
            locked_claim = self._lock_expense_claim(intent.source_id)
        if locked_claim is None:
            raise HTTPException(
                status_code=404,
                detail="Expense claim not found",
            )
        if locked_claim.status != ExpenseClaimStatus.APPROVED:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot initiate transfer - claim status is '{locked_claim.status.value}'",
            )

        # One live payout per claim: another outbound intent that was sent,
        # whose outcome is unknown, or that completed, means this one must not
        # start. Read fresh under the claim lock.
        other_live = self._find_expense_intent(
            locked_claim.claim_id,
            [
                PaymentIntentStatus.PROCESSING,
                PaymentIntentStatus.INDETERMINATE,
                PaymentIntentStatus.COMPLETED,
            ],
            exclude_intent_id=intent.intent_id,
        )
        if other_live is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Another payout for this claim is already in progress or "
                    f"completed (intent {other_live.intent_id})."
                ),
            )

        from app.services.expense.limit_service import ExpenseLimitService

        if (
            intent.currency_code != locked_claim.currency_code
            or Decimal(intent.amount) != locked_claim.net_payable_amount
        ):
            raise ValueError(
                "Transfer amount or currency no longer matches the approved claim"
            )
        if locked_claim.approver_id is None:
            raise ValueError("Payment requires an approver with a weekly budget")
        ExpenseLimitService(self.db).check_approver_weekly_budget(
            self.organization_id,
            locked_claim.approver_id,
            Decimal(intent.amount),
            exclude_intent_id=intent.intent_id,
            currency_code=intent.currency_code,
        )
        # Record the send BEFORE making it. From here until the provider's
        # answer is applied the payout is "unknown": if this request dies
        # anywhere in between, the stored record is already the right one.
        # Committing releases every lock, so the provider call below is made
        # with none held.
        sent_at = datetime.now(UTC)
        intent.status = PaymentIntentStatus.INDETERMINATE
        intent.unresolved_since = sent_at
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            "sending": True,
            "sent_at": sent_at.isoformat(),
        }
        self.db.flush()

        intent_id = intent.intent_id
        reference = intent.paystack_reference
        recipient_code = intent.transfer_recipient_code
        currency = intent.currency_code
        claim_number = (intent.intent_metadata or {}).get("claim_number", "")
        amount_kobo = int(
            (Decimal(intent.amount) * Decimal("100")).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        )
        self.db.commit()

        answer = self._send_transfer(
            paystack_config,
            amount_kobo=amount_kobo,
            recipient_code=recipient_code,
            reference=reference,
            reason=f"Expense reimbursement: {claim_number}",
            currency=currency,
        )
        return self._apply_send_answer(intent_id, answer)

    # ------------------------------------------------------------------
    # Sending: the provider call and what its answer means
    # ------------------------------------------------------------------

    def _send_transfer(
        self,
        paystack_config: PaystackConfig,
        *,
        amount_kobo: int,
        recipient_code: str,
        reference: str,
        reason: str,
        currency: str,
    ) -> SimpleNamespace:
        """Call the provider and classify what came back. Holds no database lock.

        Returns ``kind`` and the evidence:

        * ``answer`` - a readable transfer answer (``result``);
        * ``refused`` - the provider clearly refused, and verification agrees
          it has no such transfer (``error``);
        * ``unknown`` - nothing can be concluded (``error``).
        """
        try:
            with PaystackClient(paystack_config) as client:
                try:
                    result = client.initiate_transfer(
                        amount=amount_kobo,
                        recipient_code=recipient_code,
                        reference=reference,
                        reason=reason,
                        currency=currency,
                    )
                    return SimpleNamespace(kind="answer", result=result, error=None)
                except Exception as first_error:  # noqa: BLE001 - classified below
                    return self._classify_failed_send(client, reference, first_error)
        except Exception as exc:  # noqa: BLE001 - client setup or teardown failed
            return SimpleNamespace(kind="unknown", result=None, error=exc)

    @staticmethod
    def _classify_failed_send(
        client: PaystackClient, reference: str, first_error: BaseException
    ) -> SimpleNamespace:
        """Verify the reference once, then decide what the failed send means."""
        try:
            verified = client.verify_transfer(reference)
        except Exception as verify_error:  # noqa: BLE001 - classified below
            if is_clear_refusal(first_error) and is_transfer_not_found(verify_error):
                return SimpleNamespace(kind="refused", result=None, error=first_error)
            return SimpleNamespace(kind="unknown", result=None, error=first_error)
        return SimpleNamespace(kind="answer", result=verified, error=None)

    def _apply_send_answer(
        self, intent_id: UUID, answer: SimpleNamespace
    ) -> PaymentIntent:
        """Record what the provider said about a send, on a fresh locked row."""
        # Claim, then intent, fresh: whatever happened while the call was in
        # flight (a notice, the reconciler) is visible here.
        intent = self._lock_transfer_intent(intent_id)
        if intent is None:
            raise HTTPException(status_code=404, detail="Payment intent not found")

        result = answer.result
        code = getattr(result, "transfer_code", None) if result is not None else None

        if intent.status != PaymentIntentStatus.INDETERMINATE:
            # Someone else settled it while the call was in flight. Keep the
            # transfer code if we have it and the row lacks one; nothing else.
            if code and not intent.transfer_code:
                intent.transfer_code = code
                self.db.flush()
            self._commit_and_refresh(intent)
            return intent

        if answer.kind == "unknown":
            reason = str(answer.error)
            self._settle_indeterminate(
                intent,
                reason=reason,
                stage="initiation",
                marker="unobserved_initiation",
                announce=True,
            )
            self._commit_and_refresh(intent)
            raise TransferOutcomeUnknown(intent.intent_id, reason)

        if answer.kind == "refused":
            self._record_failed(
                intent,
                error_message=str(answer.error),
                gateway_response={"initiation_refused": True},
            )
            self._commit_and_refresh(intent)
            raise answer.error

        status = str(getattr(result, "status", "")).lower()
        evidence = {"initiation_status": status}
        if code and not intent.transfer_code:
            intent.transfer_code = code
        if status == "failed":
            self._record_failed(
                intent,
                error_message="Transfer failed at the provider",
                gateway_response=evidence,
            )
        elif status == "reversed":
            self.process_transfer_reversal(
                intent,
                reversed_at=datetime.now(UTC),
                gateway_response=evidence,
                reason=getattr(result, "reason", None),
            )
        elif (status == "success" or status in _PAYSTACK_IN_FLIGHT_STATUSES) and not (
            code or intent.transfer_code
        ):
            # An accepted answer without a transfer code identifies nothing we
            # can poll; the outcome stays unknown and is resolved by reference.
            reason = "Provider accepted the transfer but returned no transfer code"
            self._settle_indeterminate(
                intent,
                reason=reason,
                stage="initiation",
                marker="empty_transfer_code",
                announce=True,
            )
            self._commit_and_refresh(intent)
            raise TransferOutcomeUnknown(intent.intent_id, reason)
        elif status == "success" or status in _PAYSTACK_IN_FLIGHT_STATUSES:
            # Never settled from the send answer: the notice or the poller
            # settles it, on a fresh row, with the fee.
            intent.status = PaymentIntentStatus.PROCESSING
            intent.unresolved_since = None
            intent.gateway_response = {
                **(intent.gateway_response or {}),
                **evidence,
                "sending": False,
            }
            self.db.flush()
            logger.info(
                "Initiated transfer %s for intent %s (status: %s)",
                code,
                intent.intent_id,
                status,
                extra={
                    "intent_id": str(intent.intent_id),
                    "transfer_code": code,
                    "status": status,
                },
            )
        else:
            self._record_unrecognised_transfer_status(
                intent, SimpleNamespace(status=status)
            )
        self._commit_and_refresh(intent)
        return intent

    def _record_failed(
        self,
        intent: PaymentIntent,
        *,
        error_message: str,
        gateway_response: dict[str, Any] | None = None,
    ) -> None:
        """Close an attempt as FAILED. Never touches the claim."""
        intent.status = PaymentIntentStatus.FAILED
        intent.unresolved_since = None
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            "sending": False,
            "error": error_message,
            **(gateway_response or {}),
        }
        self.db.flush()
        self._update_batch_item_status(
            intent=intent,
            status=TransferBatchItemStatus.FAILED,
            error_message=error_message,
        )
        logger.warning(
            "Transfer intent %s failed: %s",
            intent.intent_id,
            error_message,
            extra={"intent_id": str(intent.intent_id), "error": error_message},
        )

    def _settle_indeterminate(
        self,
        intent: PaymentIntent,
        *,
        reason: str,
        stage: str,
        marker: str,
        announce: bool = False,
    ) -> None:
        """Record that this transfer's outcome could not be observed.

        The one place INDETERMINATE is written, so the three ways of arriving
        at it — an initiation nobody could confirm, a poll budget spent without
        an answer, a provider status this system cannot parse — cannot drift
        into three different records of the same fact.

        ``unresolved_since`` is set ONCE. Re-stamping it on every failed
        re-check would reset the clock the operator alert is measured against,
        and a transfer nobody can account for would never age.
        """
        already_unresolved = intent.status == PaymentIntentStatus.INDETERMINATE
        intent.status = PaymentIntentStatus.INDETERMINATE
        intent.unresolved_since = intent.unresolved_since or datetime.now(UTC)
        intent.last_poll_error = reason
        unresolved_since = intent.unresolved_since
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            marker: True,
            "outcome_observed": False,
            "unresolved_since": unresolved_since.isoformat()
            if unresolved_since
            else None,
            "last_error": reason,
        }
        self.db.flush()
        self._hold_batch_item_unresolved(intent, reason=reason)

        if announce or not already_unresolved:
            observe_transfer_unresolved(stage)

        logger.error(
            "Transfer intent %s is UNRESOLVED at %s - no outcome was observed "
            "and the payout may have moved money: %s",
            intent.intent_id,
            stage,
            reason,
            extra={
                "intent_id": str(intent.intent_id),
                "reference": intent.paystack_reference,
                "organization_id": str(self.organization_id),
                "stage": stage,
                "unresolved_since": unresolved_since.isoformat()
                if unresolved_since
                else None,
                "error": reason,
            },
        )

    def _record_unrecognised_transfer_status(
        self,
        intent: PaymentIntent,
        result: Any,
    ) -> None:
        """Paystack answered with a transfer status this system cannot read.

        Not treated as an error of Paystack's and not retried on the fast loop:
        asking again returns the same word. It is an observation we cannot
        interpret, which is a non-observation, and the slow reconciler will keep
        asking until the word becomes one we know or an operator decides.
        """
        reason = f"Unrecognised Paystack transfer status: {result.status!r}"
        self._settle_indeterminate(
            intent,
            reason=reason,
            stage="unrecognised_status",
            marker="unrecognised_transfer_status",
        )

    def build_transfer_result(self, intent: PaymentIntent) -> dict[str, Any]:
        """Build transfer result with claim status and user-facing message.

        Args:
            intent: The updated payment intent after transfer initiation.

        Returns:
            Dict with completed_immediately, claim_status, and message keys.
        """
        from app.models.expense.expense_claim import ExpenseClaim

        claim_status: str | None = None
        if intent.source_type == "EXPENSE_CLAIM" and intent.source_id:
            claim = self.db.get(ExpenseClaim, intent.source_id)
            if claim:
                claim_status = claim.status.value

        completed_immediately = intent.status == PaymentIntentStatus.COMPLETED
        if completed_immediately:
            message = "Transfer completed successfully! The expense claim has been marked as paid."
        elif intent.status == PaymentIntentStatus.FAILED:
            message = "Transfer failed. Please check the error and try again."
        elif intent.status == PaymentIntentStatus.INDETERMINATE:
            # Deliberately not "failed, try again": the money may have moved.
            # The one thing the operator must not do here is retry.
            message = (
                "Transfer outcome is UNKNOWN. Paystack did not confirm what "
                "happened, so this payout may or may not have gone out. Do "
                "NOT retry it — it is being reconciled automatically, and the "
                "claim stays approved and unpaid until a real outcome is "
                "obtained."
            )
        else:
            message = "Transfer initiated and is being processed. You will be notified when complete."

        return {
            "completed_immediately": completed_immediately,
            "claim_status": claim_status,
            "message": message,
        }

    def process_successful_transfer(
        self,
        intent: PaymentIntent,
        completed_at: datetime,
        gateway_response: dict[str, Any],
        fee_kobo: int | None = None,
        provider_amount_kobo: Any = None,
        provider_currency: Any = None,
    ) -> None:
        """Settle a transfer the provider reports as successful.

        The one way to COMPLETED. Reads the intent fresh under lock, then:
        records the payment on the claim, posts the reimbursement and the fee,
        each in its own savepoint so a database error in one cannot undo the
        fact that the money was sent. No commit here: callers own that.
        """
        from app.models.expense.expense_claim import ExpenseClaimStatus

        # Pending changes on the passed object are written first, because the
        # fresh read below replaces its attributes.
        self.db.flush()

        # Claim row first, then the intent (the order every payout path uses).
        self._lock_claim_row(intent.source_type, intent.source_id)
        locked_intent = self.db.execute(
            select(PaymentIntent)
            .where(
                PaymentIntent.intent_id == intent.intent_id,
                PaymentIntent.organization_id == self.organization_id,
            )
            .with_for_update(nowait=False)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

        if not locked_intent:
            logger.warning(
                "Transfer intent %s not found during processing",
                intent.intent_id,
            )
            raise HTTPException(status_code=404, detail="Transfer intent not found")
        intent = locked_intent

        if intent.status == PaymentIntentStatus.COMPLETED:
            # Already settled. Only a fee that arrives later is still news.
            if fee_kobo and fee_kobo > 0 and not intent.fee_amount:
                claim = self._load_claim_for_intent(intent)
                self._record_fee(intent, claim, fee_kobo, completed_at)
            else:
                logger.info("Transfer intent %s already completed", intent.intent_id)
            return
        if intent.status == PaymentIntentStatus.REVERSED:
            logger.info(
                "Transfer intent %s was reversed; not settling", intent.intent_id
            )
            return

        claim = self._load_claim_for_intent(intent)
        needs_finance = False
        if not self._provider_matches_intent(
            intent, provider_amount_kobo, provider_currency
        ):
            needs_finance = True
            logger.error(
                "Transfer %s succeeded but the provider's amount or currency "
                "differs from the payout record; it needs Finance",
                intent.intent_id,
                extra={
                    "intent_id": str(intent.intent_id),
                    "organization_id": str(self.organization_id),
                },
            )
        elif claim is not None and not self._intent_matches_claim(intent, claim):
            # What was sent is not what the claim says now. The payout is
            # recorded as it happened; the claim is left for Finance.
            needs_finance = True
            logger.error(
                "Transfer %s succeeded for %s %s but claim %s now says %s %s; "
                "the claim was left alone and needs Finance",
                intent.intent_id,
                intent.currency_code,
                intent.amount,
                claim.claim_id,
                claim.currency_code,
                claim.net_payable_amount,
                extra={
                    "intent_id": str(intent.intent_id),
                    "claim_id": str(claim.claim_id),
                    "organization_id": str(self.organization_id),
                },
            )
        elif claim is not None:
            if claim.status == ExpenseClaimStatus.APPROVED:
                try:
                    with self.db.begin_nested():
                        from app.services.expense.expense_service import (
                            ExpenseService,
                        )

                        claim = ExpenseService(self.db).mark_paid(
                            self.organization_id,
                            claim.claim_id,
                            payment_reference=intent.paystack_reference,
                            payment_date=completed_at.date(),
                            send_notification=False,
                            skip_budget_check=True,
                            paid_at=completed_at,
                        )
                except Exception as paid_error:
                    if is_db_clash(paid_error):
                        raise
                    needs_finance = True
                    logger.exception(
                        "Failed to mark claim %s as PAID after successful "
                        "transfer %s - requires manual resolution",
                        intent.source_id,
                        intent.intent_id,
                    )
                else:
                    if not (
                        claim.status == ExpenseClaimStatus.PAID
                        and claim.payment_reference == intent.paystack_reference
                    ):
                        needs_finance = True
                        logger.error(
                            "Transfer %s succeeded but claim %s is still %s "
                            "after the paid step; it needs Finance",
                            intent.intent_id,
                            claim.claim_id,
                            claim.status.value,
                            extra={
                                "intent_id": str(intent.intent_id),
                                "claim_id": str(claim.claim_id),
                                "organization_id": str(self.organization_id),
                            },
                        )
            elif (
                claim.status == ExpenseClaimStatus.PAID
                and claim.payment_reference == intent.paystack_reference
            ):
                pass
            else:
                needs_finance = True
                logger.error(
                    "Transfer %s succeeded but claim %s is %s with payment "
                    "reference %s; the claim was left alone and needs Finance",
                    intent.intent_id,
                    claim.claim_id,
                    claim.status.value,
                    claim.payment_reference,
                    extra={
                        "intent_id": str(intent.intent_id),
                        "claim_id": str(claim.claim_id),
                        "organization_id": str(self.organization_id),
                    },
                )
        elif intent.source_type == "EXPENSE_CLAIM" and intent.source_id:
            logger.warning(
                "Expense claim not found for transfer intent %s. "
                "source_id=%s. Payment marked complete but claim not updated.",
                intent.intent_id,
                intent.source_id,
            )

        # Update intent
        intent.status = PaymentIntentStatus.COMPLETED
        intent.unresolved_since = None
        intent.paid_at = completed_at
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            **gateway_response,
            "sending": False,
            **({"needs_finance": True} if needs_finance else {}),
        }
        self.db.flush()

        fee_amount = None
        if fee_kobo and fee_kobo > 0:
            fee_amount = Decimal(fee_kobo) / Decimal("100")
            intent.fee_amount = fee_amount

        # Update batch item if this transfer is part of a batch
        self._update_batch_item_status(
            intent=intent,
            status=TransferBatchItemStatus.COMPLETED,
            completed_at=completed_at,
            fee_amount=fee_amount,
        )

        paid_by_this_transfer = (
            claim is not None
            and claim.status == ExpenseClaimStatus.PAID
            and claim.payment_reference == intent.paystack_reference
        )
        if paid_by_this_transfer and claim is not None:
            self._post_reimbursement(intent, claim, completed_at)
        elif claim is not None and needs_finance:
            logger.info(
                "Reimbursement for claim %s not posted - the claim is not paid "
                "by this transfer",
                claim.claim_id,
            )

        if fee_amount and fee_amount > Decimal("0"):
            self._post_fee_for(intent, claim, completed_at)

        if (intent.gateway_response or {}).get("needs_finance"):
            self._notify_needs_finance(intent, "needs_finance_notified")

        logger.info(
            f"Processed successful transfer for intent {intent.intent_id}",
            extra={
                "intent_id": str(intent.intent_id),
                "source_type": intent.source_type,
                "source_id": str(intent.source_id) if intent.source_id else None,
                "fee_amount": str(fee_amount) if fee_amount else None,
            },
        )

    @staticmethod
    def intent_needs_finance(intent: PaymentIntent) -> bool:
        """The payout carries a flag asking Finance to look at it."""
        response = intent.gateway_response or {}
        return bool(
            response.get("needs_finance") or response.get("reversal_needs_finance")
        )

    def _notify_needs_finance(self, intent: PaymentIntent, mark: str) -> None:
        """Tell the people who hold the reimbursement permission.

        Once per payout and per kind of problem: ``mark`` is the key kept on the
        payout, and it is set only when at least one person was told. Runs in a
        savepoint: a notification problem never undoes the payout record.
        """
        response = intent.gateway_response or {}
        if response.get(mark) or not intent.source_id:
            return
        told = 0
        try:
            with self.db.begin_nested():
                from app.models.notification import (
                    EntityType,
                    NotificationChannel,
                    NotificationType,
                )
                from app.services.notification import NotificationService
                from app.services.rbac import get_users_with_permission

                recipients = {
                    person_role.person_id
                    for person_role in get_users_with_permission(
                        self.db, self.organization_id, "expense:claims:reimburse"
                    )
                }
                if recipients:
                    NotificationService().create_many(
                        self.db,
                        self.organization_id,
                        recipients,
                        EntityType.EXPENSE,
                        intent.source_id,
                        NotificationType.ALERT,
                        "Payout needs Finance",
                        f"Payout {intent.paystack_reference} needs Finance.",
                        channel=NotificationChannel.BOTH,
                        action_url=f"/finance/payments/reimburse/{intent.source_id}",
                    )
                    told = len(recipients)
        except Exception as notify_error:  # noqa: BLE001 - never undoes the payout
            if is_db_clash(notify_error):
                raise
            logger.exception(
                "Could not notify Finance about payout %s", intent.intent_id
            )
            return
        if told == 0:
            logger.error(
                "Payout %s needs Finance and nobody holds the reimbursement "
                "permission to be told",
                intent.intent_id,
            )
            return
        intent.gateway_response = {**response, mark: True}
        self.db.flush()

    @staticmethod
    def intent_problem_open(intent: PaymentIntent, claim: Any) -> bool:
        """A flagged payout whose problem has not been dealt with yet.

        Derived, not stored: the amount problem is open while the claim is not
        paid by this payout; the reversal problem is open while its entries are
        still not posted.
        """
        response = intent.gateway_response or {}
        if response.get("reversal_needs_finance") and response.get(
            "reversal_posting_pending"
        ):
            return True
        if response.get("needs_finance"):
            return not (
                claim is not None
                and claim.status.value == "PAID"
                and claim.payment_reference == intent.paystack_reference
            )
        return False

    @staticmethod
    def _intent_matches_claim(intent: PaymentIntent, claim: Any) -> bool:
        """The amount and currency sent are the amount and currency now owed."""
        owed = getattr(claim, "net_payable_amount", None)
        if owed is None or intent.amount is None:
            return False
        if Decimal(str(owed)) != Decimal(str(intent.amount)):
            return False
        currency = getattr(claim, "currency_code", None)
        return not currency or currency == intent.currency_code

    @staticmethod
    def _provider_matches_intent(
        intent: PaymentIntent, amount_kobo: Any = None, currency: Any = None
    ) -> bool:
        """The provider's amount and currency, where stated, are the intent's."""
        if isinstance(amount_kobo, (int, float, Decimal)) and not isinstance(
            amount_kobo, bool
        ):
            sent = (Decimal(str(intent.amount)) * Decimal("100")).to_integral_value(
                rounding=ROUND_HALF_UP
            )
            if abs(Decimal(str(amount_kobo)) - sent) > OUTBOUND_AMOUNT_TOLERANCE_KOBO:
                return False
        if isinstance(currency, str) and currency:
            if currency.upper() != str(intent.currency_code).upper():
                return False
        return True

    def _load_claim_for_intent(self, intent: PaymentIntent) -> Any:
        """The expense claim an intent pays, read fresh; None for other sources."""
        if intent.source_type != "EXPENSE_CLAIM" or not intent.source_id:
            return None
        return self._lock_expense_claim(intent.source_id)

    def _post_reimbursement(
        self, intent: PaymentIntent, claim: Any, completed_at: datetime
    ) -> None:
        """Post the reimbursement once, in a savepoint."""
        if claim.reimbursement_journal_id:
            return
        if not intent.bank_account_id:
            logger.info(
                f"Expense reimbursement {claim.claim_number} not posted to GL - "
                "no transfer bank account configured in payment settings",
            )
            return
        system_user_id = claim.created_by_id
        if not system_user_id:
            logger.warning(
                "Expense reimbursement not posted - missing user ID",
                extra={"claim_id": str(claim.claim_id)},
            )
            return
        try:
            from app.services.expense.expense_posting_adapter import (
                ExpensePostingAdapter,
            )

            with self.db.begin_nested():
                posting_result = ExpensePostingAdapter.post_expense_reimbursement(
                    db=self.db,
                    organization_id=self.organization_id,
                    claim_id=claim.claim_id,
                    posting_date=completed_at.date(),
                    posted_by_user_id=system_user_id,
                    bank_account_id=intent.bank_account_id,
                    payment_reference=intent.paystack_reference,
                    idempotency_key=ExpensePostingAdapter.reimbursement_key(
                        self.db,
                        self.organization_id,
                        claim.claim_id,
                        intent.paystack_reference,
                    ),
                    correlation_id=str(intent.intent_id),
                )
                if not posting_result.success:
                    # Leave nothing half-made behind: undo the savepoint.
                    raise _PostingRefused(posting_result.message)
            logger.info(
                f"Auto-posted expense reimbursement {claim.claim_number} to GL",
                extra={
                    "claim_id": str(claim.claim_id),
                    "journal_entry_id": str(posting_result.journal_entry_id),
                },
            )
        except Exception as post_error:  # noqa: BLE001 - payment is still recorded
            if is_db_clash(post_error):
                raise
            logger.warning(
                f"Failed to auto-post reimbursement for claim {claim.claim_id}: {post_error}",
                extra={"claim_id": str(claim.claim_id), "error": str(post_error)},
            )

    def _post_fee_for(
        self, intent: PaymentIntent, claim: Any, completed_at: datetime
    ) -> None:
        """Post the transfer fee once, in a savepoint."""
        if intent.fee_journal_id or not intent.bank_account_id:
            return
        if not intent.fee_amount or intent.fee_amount <= Decimal("0"):
            return
        try:
            with self.db.begin_nested():
                self._post_transfer_fee(
                    intent=intent,
                    fee_amount=intent.fee_amount,
                    posting_date=completed_at.date(),
                    system_user_id=claim.created_by_id if claim else None,
                )
        except Exception as fee_error:  # noqa: BLE001 - payment is still recorded
            if is_db_clash(fee_error):
                raise
            logger.warning(
                "Transfer fee for intent %s not posted: %s",
                intent.intent_id,
                fee_error,
            )

    def _record_fee(
        self,
        intent: PaymentIntent,
        claim: Any,
        fee_kobo: int,
        completed_at: datetime,
    ) -> None:
        """Save a fee that arrived after settlement, and post it once."""
        intent.fee_amount = Decimal(fee_kobo) / Decimal("100")
        self.db.flush()
        self._post_fee_for(intent, claim, completed_at)

    def _post_transfer_fee(
        self,
        intent: PaymentIntent,
        fee_amount: Decimal,
        posting_date,
        system_user_id: UUID | None,
    ) -> None:
        """
        Post transfer fee to GL if fee account is configured.

        Args:
            intent: Payment intent with fee details
            fee_amount: Fee amount in currency units
            posting_date: Date for posting
            system_user_id: User ID for audit trail
        """
        # Get fee expense account from settings
        fee_account_id = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_transfer_fee_account_id",
            organization_id=self.organization_id,
        )

        if not fee_account_id:
            logger.debug(
                "Transfer fee not posted - no fee account configured",
                extra={"intent_id": str(intent.intent_id), "fee": str(fee_amount)},
            )
            return

        if not system_user_id:
            logger.warning(
                "Transfer fee not posted - no user ID available",
                extra={"intent_id": str(intent.intent_id)},
            )
            return

        try:
            from app.services.expense.expense_posting_adapter import (
                ExpensePostingAdapter,
            )

            fee_account_uuid = coerce_uuid(fee_account_id)

            if intent.bank_account_id is None:
                logger.warning(
                    "Transfer fee not posted - missing bank account",
                    extra={"intent_id": str(intent.intent_id)},
                )
                return

            fee_result = ExpensePostingAdapter.post_transfer_fee(
                db=self.db,
                organization_id=self.organization_id,
                posting_date=posting_date,
                posted_by_user_id=system_user_id,
                fee_amount=fee_amount,
                bank_account_id=intent.bank_account_id,
                fee_expense_account_id=fee_account_uuid,
                reference=intent.paystack_reference,
                description=f"Paystack transfer fee: {intent.paystack_reference}",
                correlation_id=str(intent.intent_id),
            )

            if not fee_result.success:
                raise _PostingRefused(fee_result.message)
            intent.fee_journal_id = fee_result.journal_entry_id
            logger.info(
                "Posted transfer fee to GL",
                extra={
                    "intent_id": str(intent.intent_id),
                    "fee": str(fee_amount),
                    "journal_id": str(fee_result.journal_entry_id),
                },
            )
        except _PostingRefused:
            raise
        except Exception as e:
            if is_db_clash(e):
                raise
            raise _PostingRefused(str(e)) from e

    def _update_batch_item_status(
        self,
        intent: PaymentIntent,
        status: TransferBatchItemStatus,
        completed_at: datetime | None = None,
        fee_amount: Decimal | None = None,
        error_message: str | None = None,
    ) -> None:
        """
        Update batch item status if the intent is part of a batch.

        Also updates batch totals when items complete or fail.

        Args:
            intent: The payment intent
            status: New status for the batch item
            completed_at: When the transfer completed (for COMPLETED status)
            fee_amount: Transfer fee (for COMPLETED status)
            error_message: Error description (for FAILED status)
        """
        # Find batch item by payment intent
        batch_item = self.db.scalar(
            select(TransferBatchItem).where(
                TransferBatchItem.payment_intent_id == intent.intent_id
            )
        )

        if not batch_item:
            # Intent is not part of a batch
            return

        # Update batch item
        batch_item.status = status
        if completed_at:
            batch_item.completed_at = completed_at
        if fee_amount:
            batch_item.fee_amount = fee_amount
        if error_message:
            batch_item.error_message = error_message[:500] if error_message else None

        # Update batch totals
        batch = batch_item.batch
        if batch:
            batch.update_totals()

            # Update batch status based on item completion
            all_items = batch.items
            total = len(all_items)
            completed = batch.completed_count
            failed = batch.failed_count

            if completed + failed == total:
                # All items are finalized
                if failed == 0:
                    batch.status = TransferBatchStatus.COMPLETED
                elif completed == 0:
                    batch.status = TransferBatchStatus.FAILED
                else:
                    batch.status = TransferBatchStatus.PARTIALLY_COMPLETED

        self.db.flush()

        logger.info(
            f"Updated batch item for intent {intent.intent_id} to {status.value}",
            extra={
                "intent_id": str(intent.intent_id),
                "batch_item_id": str(batch_item.item_id),
                "batch_id": str(batch_item.batch_id),
            },
        )

    def _hold_batch_item_unresolved(
        self,
        intent: PaymentIntent,
        *,
        reason: str,
    ) -> None:
        """Note an unresolved outcome on a batch item WITHOUT settling it.

        `TransferBatchItemStatus` has four members and every one of them is a
        claim: PENDING, PROCESSING, COMPLETED, FAILED. There is no member for
        "unknown", and writing FAILED here would repeat the exact conflation
        this change exists to remove — one level up, where it would also
        finalize the parent batch, because `_update_batch_item_status` rolls a
        batch to COMPLETED/FAILED/PARTIALLY_COMPLETED as soon as
        ``completed + failed == total``.

        So the item's STATUS is deliberately left where it is. That keeps the
        batch un-finalized, which is true: a batch containing a payout nobody
        can account for is not finished. The reason is recorded on the item so
        the situation is visible rather than merely absent.

        No new enum member and no migration: the batch tables survive only as
        payout history (ADR-0005 §4), nothing creates batches any more, and
        adding a fifth status to a dormant vocabulary would be inventing a
        contract for a writer that does not exist.
        """
        batch_item = self.db.scalar(
            select(TransferBatchItem).where(
                TransferBatchItem.payment_intent_id == intent.intent_id
            )
        )
        if not batch_item:
            return

        batch_item.error_message = f"UNRESOLVED: {reason}"[:500]
        self.db.flush()
        logger.warning(
            "Batch item for intent %s held UNRESOLVED - its batch cannot be "
            "finalized until the payout outcome is known",
            intent.intent_id,
            extra={
                "intent_id": str(intent.intent_id),
                "batch_item_id": str(batch_item.item_id),
                "batch_id": str(batch_item.batch_id),
            },
        )

    def mark_transfer_failed(
        self,
        intent: PaymentIntent,
        error_message: str,
        gateway_response: dict[str, Any] | None = None,
    ) -> None:
        """Record that the provider reports a transfer as failed.

        Reads the row fresh under lock. A completed transfer is never reopened
        by a failure notice: that raises, so the notice is kept as received and
        a person can check. A transfer already failed or reversed is left as is.
        The claim is never touched here.
        """
        self.db.flush()
        locked = self._lock_transfer_intent(intent.intent_id)
        if locked is None:
            raise HTTPException(status_code=404, detail="Transfer intent not found")
        if locked.status == PaymentIntentStatus.COMPLETED:
            raise HTTPException(
                status_code=409,
                detail="A completed transfer cannot be marked failed",
            )
        if locked.status in (PaymentIntentStatus.FAILED, PaymentIntentStatus.REVERSED):
            return
        self._record_failed(
            locked,
            error_message=error_message,
            gateway_response=gateway_response,
        )

    def poll_transfer_status(
        self,
        intent: PaymentIntent,
        paystack_config: PaystackConfig,
    ) -> PaymentIntent:
        """
        Poll Paystack for transfer status (fallback for missed webhooks).

        Use this to check status of transfers stuck in PROCESSING state.

        Args:
            intent: The payment intent with transfer_code
            paystack_config: Paystack credentials

        Returns:
            Updated PaymentIntent
        """
        if intent.direction != PaymentDirection.OUTBOUND:
            raise ValueError("Can only poll transfer status for OUTBOUND payments")

        if intent.status not in (
            PaymentIntentStatus.PROCESSING,
            PaymentIntentStatus.INDETERMINATE,
        ):
            logger.debug(f"Intent {intent.intent_id} not in a pollable state")
            return intent

        # Paystack's /transfer/verify/{reference} looks up by the merchant's
        # reference, so the REFERENCE is what is actually required here.
        if not intent.paystack_reference:
            logger.warning(f"Intent {intent.intent_id} has no paystack_reference")
            return intent

        # A missing transfer_code still means something went wrong for a
        # PROCESSING intent, and it is left alone. For an INDETERMINATE one it
        # is EXPECTED — the initiate call never came back with a code, which is
        # precisely why nobody knows what happened — and refusing to verify
        # would leave the intents that most need asking about permanently
        # unasked (ADR-0007).
        if (
            not intent.transfer_code
            and intent.status != PaymentIntentStatus.INDETERMINATE
        ):
            logger.warning(f"Intent {intent.intent_id} has no transfer_code")
            return intent

        with PaystackClient(paystack_config) as client:
            result = client.verify_transfer(intent.paystack_reference)

        if result.status == "success":
            self.process_successful_transfer(
                intent,
                completed_at=datetime.now(UTC),
                gateway_response={"polled": True, "transfer_status": result.status},
                fee_kobo=result.fee,
                provider_amount_kobo=result.amount,
                provider_currency=result.currency,
            )
        elif result.status == "failed":
            self.mark_transfer_failed(
                intent,
                error_message=f"Transfer failed: {result.reason or 'Unknown'}",
                gateway_response={"polled": True, "transfer_status": result.status},
            )
        elif result.status == "reversed":
            self.process_transfer_reversal(
                intent,
                reversed_at=datetime.now(UTC),
                gateway_response={"polled": True, "transfer_status": result.status},
                reason=result.reason,
            )
        elif result.status in _PAYSTACK_IN_FLIGHT_STATUSES:
            logger.info(
                f"Transfer {intent.transfer_code} still pending: {result.status}",
            )
            if intent.status == PaymentIntentStatus.INDETERMINATE:
                # The provider has the transfer and it is moving: the outcome
                # is no longer unknown.
                intent.status = PaymentIntentStatus.PROCESSING
                intent.unresolved_since = None
                if result.transfer_code and not intent.transfer_code:
                    intent.transfer_code = result.transfer_code
                self.db.flush()
        else:
            # An unrecognised status is not "still pending". Treating it as one
            # is how a transfer Paystack has already settled sits in PROCESSING
            # for twenty minutes and then gets stamped FAILED by the circuit
            # breaker — a verdict manufactured out of a word we did not parse.
            # We did not observe an outcome, so we say so (ADR-0007).
            self._record_unrecognised_transfer_status(intent, result)

        return intent

    # ------------------------------------------------------------------
    # Scheduled reconciliation of in-flight transfers
    #
    # `app.tasks.expense.poll_stuck_expense_transfers` used to select these
    # intents, promote PENDING to PROCESSING, count the attempts and stamp
    # FAILED itself — a second writer of `PaymentIntent.status` with no tests
    # around it. The decisions live here now; the worker only supplies the
    # sessions and aggregates what it is told.
    #
    # Those sessions are TENANT sessions. The selections below first ran under
    # `cross_org_session`, which lifts only the SQLAlchemy listener and never
    # PostgreSQL RLS — so under `app_user` they matched nothing and the poller
    # reported a clean run forever. See ADR-0005's 2026-08-28 amendment.
    # ------------------------------------------------------------------

    @staticmethod
    def find_stale_pending_transfer_intents(
        db: Session,
        *,
        now: datetime | None = None,
    ) -> dict[UUID, list[UUID]]:
        """Outbound expense intents that expired before a transfer was started.

        Selection only — the caller runs this inside each tenant's own session
        (``app.tasks.expense.poll_stuck_expense_transfers`` fans out over
        ``for_each_organization``), and every decision about a selected row is
        re-taken, and re-proved under a lock, by
        :meth:`expire_stale_pending_transfer`. The re-proof is not redundant
        just because the selection now shares the session: a transfer initiated
        between the two has already moved the row.

        There is deliberately no ``organization_id`` predicate: the session is
        the organization, and adding one here would make this method look
        usable on an unscoped session. Returns organization id -> intent ids —
        at most one key inside a tenant session, which is what lets the caller
        read the mapping back by the organization it is holding and treat
        anything else as not its to touch.
        """
        moment = now or datetime.now(UTC)
        rows = db.execute(
            select(PaymentIntent.intent_id, PaymentIntent.organization_id).where(
                PaymentIntent.direction == PaymentDirection.OUTBOUND,
                PaymentIntent.status == PaymentIntentStatus.PENDING,
                PaymentIntent.source_type == "EXPENSE_CLAIM",
                PaymentIntent.transfer_code.is_(None),
                PaymentIntent.expires_at.isnot(None),
                PaymentIntent.expires_at <= moment,
            )
        ).all()
        return PaymentService._group_by_organization(rows)

    @staticmethod
    def find_stuck_transfer_intents(
        db: Session,
        *,
        now: datetime | None = None,
        min_age: timedelta = TRANSFER_POLL_MIN_AGE,
        max_poll_attempts: int = TRANSFER_POLL_MAX_ATTEMPTS,
    ) -> dict[UUID, list[UUID]]:
        """Outbound expense transfers that have a transfer code but no verdict.

        Includes PENDING rows that already carry a ``transfer_code``: the money
        may have left even though the row never reached PROCESSING, so they are
        reconciled rather than assumed dead.

        Selection only, run inside the tenant's own session; see
        :meth:`find_stale_pending_transfer_intents`.

        Returns organization id -> intent ids.
        """
        cutoff = (now or datetime.now(UTC)) - min_age
        rows = db.execute(
            select(PaymentIntent.intent_id, PaymentIntent.organization_id).where(
                PaymentIntent.direction == PaymentDirection.OUTBOUND,
                PaymentIntent.status.in_(
                    [
                        PaymentIntentStatus.PROCESSING,
                        PaymentIntentStatus.PENDING,
                    ]
                ),
                PaymentIntent.source_type == "EXPENSE_CLAIM",
                PaymentIntent.transfer_code.isnot(None),
                PaymentIntent.created_at < cutoff,
                PaymentIntent.poll_count < max_poll_attempts,
            )
        ).all()
        return PaymentService._group_by_organization(rows)

    @staticmethod
    def find_indeterminate_transfer_intents(
        db: Session,
        *,
        organization_id: UUID,
    ) -> list[UUID]:
        """Outbound expense transfers whose outcome was never observed.

        The slow lane. `find_stuck_transfer_intents` deliberately does not see
        these — its predicate is PENDING/PROCESSING and it carries an attempt
        cap, so an INDETERMINATE intent drops out of the two-minute loop by
        construction rather than by remembering to exclude it. This selector
        replaces the cap with a separate, uncapped predicate: an unresolved
        payout is asked about for as long as it stays unresolved, because no
        quantity of elapsed time converts "we do not know" into a verdict.

        Selection only; every decision is re-taken and re-proved under a lock in
        :meth:`resolve_indeterminate_transfer`. The organization is mandatory:
        the scheduler discovers tenant identifiers through the narrow tenant
        catalogue and performs this read inside that tenant's own RLS session.
        """
        return list(
            db.scalars(
                select(PaymentIntent.intent_id)
                .where(
                    PaymentIntent.organization_id == organization_id,
                    PaymentIntent.direction == PaymentDirection.OUTBOUND,
                    PaymentIntent.source_type == "EXPENSE_CLAIM",
                    PaymentIntent.status.in_(
                        [
                            PaymentIntentStatus.INDETERMINATE,
                            PaymentIntentStatus.PROCESSING,
                        ]
                    ),
                    or_(
                        PaymentIntent.status == PaymentIntentStatus.INDETERMINATE,
                        PaymentIntent.poll_count >= TRANSFER_POLL_MAX_ATTEMPTS,
                    ),
                )
                .order_by(
                    func.coalesce(
                        PaymentIntent.unresolved_since, PaymentIntent.created_at
                    ).asc()
                )
            ).all()
        )

    @staticmethod
    def oldest_unresolved_transfer_age(
        db: Session,
        *,
        organization_id: UUID,
        now: datetime | None = None,
    ) -> timedelta:
        """Age of this tenant's longest-unresolved payout, or zero.

        The caller aggregates the maximum across tenant-scoped reads. Keeping
        the organization argument mandatory prevents this metric helper from
        becoming a new cross-tenant read path.
        """
        moment = now or datetime.now(UTC)
        oldest = db.scalar(
            select(
                func.min(
                    func.coalesce(
                        PaymentIntent.unresolved_since, PaymentIntent.created_at
                    )
                )
            ).where(
                PaymentIntent.organization_id == organization_id,
                PaymentIntent.direction == PaymentDirection.OUTBOUND,
                PaymentIntent.source_type == "EXPENSE_CLAIM",
                or_(
                    PaymentIntent.status == PaymentIntentStatus.INDETERMINATE,
                    and_(
                        PaymentIntent.status == PaymentIntentStatus.PROCESSING,
                        PaymentIntent.poll_count >= TRANSFER_POLL_MAX_ATTEMPTS,
                    ),
                ),
            )
        )
        if oldest is None:
            return timedelta(0)
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        return max(moment - oldest, timedelta(0))

    @staticmethod
    def _group_by_organization(rows) -> dict[UUID, list[UUID]]:
        grouped: dict[UUID, list[UUID]] = {}
        for intent_id, organization_id in rows:
            grouped.setdefault(organization_id, []).append(intent_id)
        return grouped

    def resolve_transfer_polling_config(self) -> PaystackConfig | None:
        """Paystack credentials for this organization, or None if unconfigured.

        Deliberately distinct from the API layer's config builder: this one
        reads the separately stored ``paystack_webhook_secret`` and tolerates
        it being absent, because the polling path never verifies a signature.
        Preserved as it was in the worker rather than unified — unifying the
        webhook secret across paths is a signature-verification change and does
        not belong in a single-writer fix.
        """
        secret_key = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_secret_key",
            organization_id=self.organization_id,
        )
        public_key = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_public_key",
            organization_id=self.organization_id,
        )
        webhook_secret = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_webhook_secret",
            organization_id=self.organization_id,
        )
        if not secret_key or not public_key:
            return None
        return PaystackConfig(
            secret_key=str(secret_key),
            public_key=str(public_key),
            webhook_secret=str(webhook_secret or ""),
        )

    def _lock_transfer_intent(self, intent_id: UUID) -> PaymentIntent | None:
        """Load one of this organization's intents FOR UPDATE, refreshed.

        ``populate_existing`` matters as much as the lock. A worker holds one
        session across a whole tenant's batch and makes a network call per
        intent, so an intent loaded at the top of the batch can be minutes
        stale by the time it is acted on — and SQLAlchemy would hand back the
        identity-mapped copy, showing PENDING for a row a webhook has since
        moved to COMPLETED. Writing the worker's view back over that is how a
        settled transfer gets re-posted to the ledger.
        """
        # Claim row first (the order every payout path uses), found through an
        # unlocked read of the intent's key columns; the intent is then locked
        # and re-read below, so nothing decided here rests on the first read.
        source = self.db.execute(
            select(PaymentIntent.source_type, PaymentIntent.source_id).where(
                PaymentIntent.intent_id == coerce_uuid(intent_id),
                PaymentIntent.organization_id == self.organization_id,
            )
        ).first()
        if source is not None and source[0] == "EXPENSE_CLAIM" and source[1]:
            self._lock_claim_row(source[0], source[1])
        return self.db.scalars(
            select(PaymentIntent)
            .where(
                PaymentIntent.intent_id == coerce_uuid(intent_id),
                PaymentIntent.organization_id == self.organization_id,
            )
            .with_for_update(nowait=False)
            .execution_options(populate_existing=True)
        ).one_or_none()

    @staticmethod
    def _is_stale_pending_transfer(intent: PaymentIntent, now: datetime) -> bool:
        """The premise :meth:`find_stale_pending_transfer_intents` selected on."""
        return (
            intent.direction == PaymentDirection.OUTBOUND
            and intent.status == PaymentIntentStatus.PENDING
            and intent.source_type == "EXPENSE_CLAIM"
            and intent.transfer_code is None
            and intent.expires_at is not None
            and intent.expires_at <= now
        )

    def expire_stale_pending_transfer(
        self,
        intent_id: UUID,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Expire one intent whose transfer was never initiated. True if expired.

        The premise is re-proved here, under a row lock, because it was
        established in a different session: a transfer initiated in that gap
        has already moved the row to PROCESSING and may have moved money.
        Stamping EXPIRED over that would hide an in-flight payout.
        """
        moment = now or datetime.now(UTC)
        intent = self._lock_transfer_intent(intent_id)
        if intent is None:
            logger.info(
                "Skipped expiring intent %s - not found in organization %s",
                intent_id,
                self.organization_id,
            )
            return False

        if not self._is_stale_pending_transfer(intent, moment):
            logger.info(
                "Skipped expiring intent %s - state moved (status=%s, transfer_code=%s)",
                intent.intent_id,
                intent.status.value,
                intent.transfer_code,
            )
            return False

        intent.status = PaymentIntentStatus.EXPIRED
        self.db.flush()
        logger.info(
            "Expired stale PENDING transfer intent %s (created %s)",
            intent.intent_id,
            intent.created_at,
        )
        return True

    def reconcile_stuck_transfer(
        self,
        intent_id: UUID,
        paystack_config: PaystackConfig,
        *,
        max_poll_attempts: int = TRANSFER_POLL_MAX_ATTEMPTS,
    ) -> TransferPollResult:
        """Ask Paystack what happened to one in-flight transfer and settle it.

        Owns every status decision the scheduled poller used to make inline:
        the promotion of a PENDING-but-initiated intent to PROCESSING, the
        attempt counting, and the circuit breaker that gives up.

        Never raises for a poll failure: the caller is a batch job and one
        unreachable transfer must not abandon the rest of the tenant's work.
        """
        intent = self._lock_transfer_intent(intent_id)
        if intent is None:
            return TransferPollResult(
                intent_id=coerce_uuid(intent_id),
                outcome=TransferPollOutcome.SKIPPED,
                poll_count=0,
                error="intent not found in this organization",
            )

        # Re-proved under the lock, for the reason in `_lock_transfer_intent`:
        # a webhook may have settled this intent since it was selected, and a
        # settled transfer is not the poller's to reopen.
        if intent.status not in (
            PaymentIntentStatus.PENDING,
            PaymentIntentStatus.PROCESSING,
        ):
            logger.info(
                "Skipped polling intent %s - already settled as %s",
                intent.intent_id,
                intent.status.value,
            )
            return TransferPollResult(
                intent_id=intent.intent_id,
                outcome=TransferPollOutcome.SKIPPED,
                poll_count=intent.poll_count,
                error=f"already settled as {intent.status.value}",
            )

        intent.poll_count += 1

        try:
            # An intent can hold a transfer_code while still PENDING when the
            # initiate call was ambiguous (timeout, duplicate reference).
            # poll_transfer_status only reconciles PROCESSING rows, so promote
            # it first: the money is in flight either way.
            if intent.status == PaymentIntentStatus.PENDING:
                intent.status = PaymentIntentStatus.PROCESSING
                self.db.flush()

            # A savepoint, so a database error while applying the answer can
            # still be recorded as a failed attempt.
            with self.db.begin_nested():
                self.poll_transfer_status(intent, paystack_config)
        except Exception as exc:  # noqa: BLE001 - recorded, never re-raised
            if is_db_clash(exc):
                raise
            return self._record_transfer_poll_failure(
                intent=intent,
                error=exc,
                max_poll_attempts=max_poll_attempts,
            )

        if intent.status == PaymentIntentStatus.COMPLETED:
            outcome = TransferPollOutcome.COMPLETED
        elif intent.status == PaymentIntentStatus.FAILED:
            outcome = TransferPollOutcome.FAILED
        elif intent.status == PaymentIntentStatus.REVERSED:
            outcome = TransferPollOutcome.REVERSED
        elif intent.status == PaymentIntentStatus.INDETERMINATE:
            # poll_transfer_status parsed a status it does not recognise.
            outcome = TransferPollOutcome.INDETERMINATE
        else:
            outcome = TransferPollOutcome.STILL_PENDING

        return TransferPollResult(
            intent_id=intent.intent_id,
            outcome=outcome,
            poll_count=intent.poll_count,
        )

    def resolve_transfer_unresolved_alert_threshold(self) -> timedelta:
        """How long a payout may stay unresolved before an operator is told.

        Config, not a constant: a deployment whose treasury desk works Lagos
        hours wants a different number from one that does not, and neither
        should have to patch code to say so. The spec's default (six hours) is
        the documented answer; the module constant is only the floor under a
        settings layer that cannot answer at all.
        """
        raw = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_transfer_unresolved_alert_hours",
            organization_id=self.organization_id,
        )
        try:
            hours = int(str(raw))
        except (TypeError, ValueError):
            hours = TRANSFER_UNRESOLVED_ALERT_HOURS_DEFAULT
        if hours < 1:
            hours = TRANSFER_UNRESOLVED_ALERT_HOURS_DEFAULT
        return timedelta(hours=hours)

    def resolve_transfer_not_found_wait(self) -> timedelta:
        """How long an unconfirmed attempt waits before not-found closes it."""
        raw = resolve_value(
            self.db,
            SettingDomain.payments,
            "paystack_transfer_not_found_after_minutes",
            organization_id=self.organization_id,
        )
        try:
            minutes = int(str(raw))
        except (TypeError, ValueError):
            minutes = TRANSFER_NOT_FOUND_AFTER_MINUTES_DEFAULT
        if minutes < 5:
            minutes = TRANSFER_NOT_FOUND_AFTER_MINUTES_DEFAULT
        return timedelta(minutes=minutes)

    def _never_received(
        self, intent: PaymentIntent, error: BaseException, now: datetime
    ) -> bool:
        """Clear not-found, no transfer code, and older than the wait."""
        if intent.transfer_code or not is_transfer_not_found(error):
            return False
        since = intent.unresolved_since
        if since is None:
            return False
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        return now - since >= self.resolve_transfer_not_found_wait()

    def resolve_indeterminate_transfer(
        self,
        intent_id: UUID,
        paystack_config: PaystackConfig,
        *,
        now: datetime | None = None,
    ) -> TransferPollResult:
        """Ask Paystack again about one payout whose outcome is unknown.

        **The only writer permitted to move an intent OUT of INDETERMINATE**,
        and it may only move it to a status Paystack itself justified —
        COMPLETED, FAILED or REVERSED — by delegating to the same three methods
        the webhook and the fast poller use. There is deliberately no "give up"
        branch and no attempt cap: a budget here would recreate the defect one
        level up, manufacturing a verdict out of repeated silence.

        Same shape as `reconcile_stuck_transfer` and for the same reason
        (ADR-0005 section 3): the premise was established by a selection in
        another session, so the row is taken by id, locked ``FOR UPDATE`` with
        ``populate_existing=True``, and re-proved to still be INDETERMINATE
        before anything is written. An intent a webhook resolved in the gap is
        reported, never overwritten.

        Never raises for a poll failure - the caller is a batch job.
        """
        moment = now or datetime.now(UTC)
        intent = self._lock_transfer_intent(intent_id)
        if intent is None:
            return TransferPollResult(
                intent_id=coerce_uuid(intent_id),
                outcome=TransferPollOutcome.SKIPPED,
                poll_count=0,
                error="intent not found in this organization",
            )

        stuck_processing = (
            intent.status == PaymentIntentStatus.PROCESSING
            and intent.poll_count >= TRANSFER_POLL_MAX_ATTEMPTS
        )
        if intent.status != PaymentIntentStatus.INDETERMINATE and not stuck_processing:
            logger.info(
                "Skipped resolving intent %s - no longer unresolved (status=%s)",
                intent.intent_id,
                intent.status.value,
            )
            return TransferPollResult(
                intent_id=intent.intent_id,
                outcome=TransferPollOutcome.SKIPPED,
                poll_count=intent.poll_count,
                error=f"already resolved as {intent.status.value}",
            )

        if not intent.paystack_reference:
            # Nothing to ask about. This should not be reachable - an intent
            # only becomes INDETERMINATE after a reference was sent - and it is
            # reported rather than settled, because "we have no way to ask" is
            # itself an unobserved outcome, not a verdict.
            return self._report_still_unresolved(
                intent, moment, "no reference to verify against"
            )

        intent.poll_count += 1

        try:
            with self.db.begin_nested():
                self.poll_transfer_status(intent, paystack_config)
        except Exception as exc:  # noqa: BLE001 - recorded, never re-raised
            if is_db_clash(exc):
                raise
            if self._never_received(intent, exc, moment):
                self._record_failed(
                    intent,
                    error_message="Transfer was not received by the provider",
                    gateway_response={"not_received": True},
                )
            else:
                intent.last_poll_error = str(exc)
                self.db.flush()
                return self._report_still_unresolved(intent, moment, str(exc))

        if intent.status == PaymentIntentStatus.COMPLETED:
            outcome = TransferPollOutcome.COMPLETED
        elif intent.status == PaymentIntentStatus.FAILED:
            outcome = TransferPollOutcome.FAILED
        elif intent.status == PaymentIntentStatus.REVERSED:
            outcome = TransferPollOutcome.REVERSED
        elif intent.status == PaymentIntentStatus.PROCESSING and not stuck_processing:
            outcome = TransferPollOutcome.STILL_PENDING
        else:
            # Still INDETERMINATE: Paystack was reached but said nothing this
            # system can turn into a verdict.
            return self._report_still_unresolved(
                intent, moment, intent.last_poll_error or "no verdict from Paystack"
            )

        # A resolved intent is no longer unresolved, and leaving the timestamp
        # behind would keep it in the alert query forever.
        intent.unresolved_since = None
        self.db.flush()
        logger.info(
            "Resolved previously unresolved transfer %s as %s after %d attempts",
            intent.intent_id,
            intent.status.value,
            intent.poll_count,
            extra={
                "intent_id": str(intent.intent_id),
                "resolved_as": intent.status.value,
            },
        )
        return TransferPollResult(
            intent_id=intent.intent_id,
            outcome=outcome,
            poll_count=intent.poll_count,
        )

    def _report_still_unresolved(
        self,
        intent: PaymentIntent,
        now: datetime,
        reason: str,
    ) -> TransferPollResult:
        """Still no verdict. Escalate once the intent is older than the threshold.

        Escalation is a log record at ERROR carrying the intent, the reference,
        the amount and how long it has been unknown - the fields an operator
        needs in order to go and look at Paystack themselves. It deliberately
        does not create a Notification: a notification needs a named recipient,
        and guessing one for a treasury exception would either spam every admin
        or silently reach nobody. The alerting rule keys on this log line and on
        ``payment_transfer_unresolved_oldest_age_seconds``.
        """
        threshold = self.resolve_transfer_unresolved_alert_threshold()
        unresolved_since = intent.unresolved_since or intent.created_at
        if unresolved_since is not None and unresolved_since.tzinfo is None:
            unresolved_since = unresolved_since.replace(tzinfo=UTC)
        age = (now - unresolved_since) if unresolved_since else timedelta(0)

        if age >= threshold:
            logger.error(
                "ESCALATION: transfer %s has had an unknown outcome for %s "
                "(threshold %s). A human must confirm with Paystack whether "
                "%s %s left the account. Reference %s.",
                intent.intent_id,
                age,
                threshold,
                intent.currency_code,
                intent.amount,
                intent.paystack_reference,
                extra={
                    "intent_id": str(intent.intent_id),
                    "organization_id": str(self.organization_id),
                    "reference": intent.paystack_reference,
                    "amount": str(intent.amount),
                    "currency": intent.currency_code,
                    "unresolved_for_seconds": int(age.total_seconds()),
                    "threshold_seconds": int(threshold.total_seconds()),
                    "needs_operator": True,
                },
            )
        else:
            logger.warning(
                "Transfer %s still unresolved after %s: %s",
                intent.intent_id,
                age,
                reason,
            )

        return TransferPollResult(
            intent_id=intent.intent_id,
            outcome=TransferPollOutcome.STILL_UNRESOLVED,
            poll_count=intent.poll_count,
            error=reason,
        )

    def _record_transfer_poll_failure(
        self,
        *,
        intent: PaymentIntent,
        error: BaseException,
        max_poll_attempts: int,
    ) -> TransferPollResult:
        """Record a failed poll attempt, and stop the fast loop once spent.

        Spending the attempt budget ends the polling and nothing more: the
        intent becomes INDETERMINATE (outcome unknown) and is handed to
        ``resolve_indeterminate_transfer``, whatever the last error was.
        """
        error_message = str(error)
        intent.last_poll_error = error_message
        logger.error(
            "Failed to poll transfer %s (attempt %d/%d): %s",
            intent.intent_id,
            intent.poll_count,
            max_poll_attempts,
            error_message,
        )

        if intent.poll_count < max_poll_attempts:
            return TransferPollResult(
                intent_id=intent.intent_id,
                outcome=TransferPollOutcome.ERRORED,
                poll_count=intent.poll_count,
                error=error_message,
            )

        # A spent budget ends the fast loop and says nothing about the money:
        # whatever the last answer was, the outcome is unknown.
        self._settle_indeterminate(
            intent,
            reason=error_message,
            stage="polling",
            marker="poll_abandoned_unobserved",
        )
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            "poll_attempts": intent.poll_count,
        }
        self.db.flush()
        return TransferPollResult(
            intent_id=intent.intent_id,
            outcome=TransferPollOutcome.INDETERMINATE,
            poll_count=intent.poll_count,
            error=error_message,
        )

    def process_transfer_reversal(
        self,
        intent: PaymentIntent,
        reversed_at: datetime,
        gateway_response: dict[str, Any],
        reason: str | None = None,
    ) -> None:
        """Record that a transfer's money came back.

        Reads the row fresh under lock. REVERSED is final. If the claim is PAID
        by this very transfer, the reimbursement and fee entries are reversed
        (new journals, nothing deleted), both journal ids are recorded, and the
        claim goes back to APPROVED. No commit here: callers own that.
        """
        from app.models.expense.expense_claim import ExpenseClaimStatus

        self.db.flush()
        locked = self._lock_transfer_intent(intent.intent_id)
        if locked is None:
            raise HTTPException(status_code=404, detail="Transfer intent not found")
        intent = locked
        if intent.status == PaymentIntentStatus.REVERSED:
            logger.info(f"Transfer intent {intent.intent_id} already reversed")
            return

        intent.status = PaymentIntentStatus.REVERSED
        intent.unresolved_since = None
        intent.gateway_response = {
            **(intent.gateway_response or {}),
            "sending": False,
            "reversal": gateway_response,
            "reversal_reason": reason,
            "reversed_at": reversed_at.isoformat(),
        }
        self.db.flush()

        # Reversals count as failures for batch tracking
        self._update_batch_item_status(
            intent=intent,
            status=TransferBatchItemStatus.FAILED,
            error_message=f"Transfer reversed: {reason or 'No reason provided'}",
        )

        claim = self._load_claim_for_intent(intent)
        if (
            claim is not None
            and claim.status == ExpenseClaimStatus.PAID
            and claim.payment_reference == intent.paystack_reference
        ):
            self._reverse_posted_entries(
                intent, claim, reversed_at, paid_by_this_transfer=True
            )
            from app.services.expense.expense_service import ExpenseService

            ExpenseService(self.db).reopen_after_return(self.organization_id, claim)
            self.db.flush()
        elif intent.fee_journal_id and intent.fee_amount:
            # A transfer that did not pay the claim still has its fee to reverse.
            self._reverse_posted_entries(intent, claim, reversed_at)

        logger.info(
            f"Processed transfer reversal for intent {intent.intent_id}",
            extra={"intent_id": str(intent.intent_id), "reason": reason},
        )

    def _reverse_posted_entries(
        self,
        intent: PaymentIntent,
        claim: Any,
        reversed_at: datetime,
        *,
        paid_by_this_transfer: bool = False,
    ) -> bool:
        """Reverse the reimbursement and fee journals of a returned transfer.

        Each posting runs in its own savepoint. Original and reversal journal
        ids are kept on the intent. The reimbursement journal reversed is the one
        recorded on this intent; the claim's current journal is read only when
        this transfer paid the claim and nothing is recorded yet. The claim's
        reimbursement journal id is cleared only once its reversal has posted,
        and only if it is still the journal that was reversed. A journal that
        was already reversed by hand counts as reversed. Returns True when
        nothing is left to post.
        """
        from app.services.expense.expense_posting_adapter import ExpensePostingAdapter

        record: dict[str, Any] = {}
        prior = intent.gateway_response or {}
        user_id = getattr(claim, "created_by_id", None) if claim is not None else None
        done = True
        failure: str | None = None

        original_id = prior.get("reimbursement_journal_id")
        if not original_id and paid_by_this_transfer and claim is not None:
            original_id = claim.reimbursement_journal_id
        if original_id and not prior.get("reimbursement_reversal_journal_id"):
            original_uuid = coerce_uuid(original_id)
            record["reimbursement_journal_id"] = str(original_uuid)
            ok = False
            try:
                with self.db.begin_nested():
                    result = ExpensePostingAdapter.post_expense_reimbursement_reversal(
                        db=self.db,
                        organization_id=self.organization_id,
                        claim_id=cast(UUID, intent.source_id),
                        original_journal_id=original_uuid,
                        posting_date=reversed_at.date(),
                        posted_by_user_id=user_id,
                        bank_account_id=intent.bank_account_id,
                        reason=f"Transfer reversed: {intent.paystack_reference}",
                        correlation_id=str(intent.intent_id),
                    )
                    if not (result.success and result.journal_entry_id):
                        raise _PostingRefused(result.message)
                ok = True
                record["reimbursement_reversal_journal_id"] = str(
                    result.journal_entry_id
                )
            except Exception as exc:  # noqa: BLE001 - recorded, retried later
                if is_db_clash(exc):
                    raise
                logger.warning("Error posting reversal: %s", exc)
                failure = str(exc)[:200]
            if ok:
                if (
                    claim is not None
                    and claim.reimbursement_journal_id == original_uuid
                ):
                    claim.reimbursement_journal_id = None
            else:
                done = False

        if (
            intent.fee_journal_id
            and intent.fee_amount
            and not prior.get("fee_reversal_journal_id")
        ):
            record["fee_journal_id"] = str(intent.fee_journal_id)
            fee_ok = False
            try:
                with self.db.begin_nested():
                    fee_result = ExpensePostingAdapter.post_transfer_fee_reversal(
                        db=self.db,
                        organization_id=self.organization_id,
                        original_journal_id=intent.fee_journal_id,
                        posting_date=reversed_at.date(),
                        posted_by_user_id=user_id,
                        fee_amount=intent.fee_amount,
                        bank_account_id=intent.bank_account_id,
                        reference=intent.paystack_reference,
                        correlation_id=str(intent.intent_id),
                    )
                    if not (fee_result.success and fee_result.journal_entry_id):
                        raise _PostingRefused(fee_result.message)
                fee_ok = True
                record["fee_reversal_journal_id"] = str(fee_result.journal_entry_id)
            except Exception as exc:  # noqa: BLE001 - recorded
                if is_db_clash(exc):
                    raise
                logger.warning("Error posting fee reversal: %s", exc)
                failure = failure or str(exc)[:200]
            if not fee_ok:
                done = False

        if not done:
            logger.error(
                "Reversal entries for returned transfer %s could not be posted "
                "and need Finance: %s",
                intent.intent_id,
                failure,
                extra={
                    "intent_id": str(intent.intent_id),
                    "organization_id": str(self.organization_id),
                },
            )
            record["reversal_needs_finance"] = True
        elif prior.get("reversal_needs_finance"):
            record["reversal_needs_finance"] = False
        intent.gateway_response = {
            **prior,
            **record,
            "reversal_posting_pending": not done,
        }
        self.db.flush()
        if not done:
            self._notify_needs_finance(intent, "reversal_needs_finance_notified")
        return done

    @staticmethod
    def find_unposted_reversal_intents(
        db: Session, *, organization_id: UUID
    ) -> list[UUID]:
        """Returned payouts of an organization whose reversal entries are pending."""
        rows = db.scalars(
            select(PaymentIntent).where(
                PaymentIntent.organization_id == organization_id,
                PaymentIntent.direction == PaymentDirection.OUTBOUND,
                PaymentIntent.source_type == "EXPENSE_CLAIM",
                PaymentIntent.status == PaymentIntentStatus.REVERSED,
            )
        ).all()
        return [
            row.intent_id
            for row in rows
            if (row.gateway_response or {}).get("reversal_posting_pending")
        ]

    def retry_unposted_reversal(
        self, intent_id: UUID, reversed_at: datetime | None = None
    ) -> bool:
        """Post the reversal entries of a returned transfer that could not post.

        Returns True when nothing is left pending. No commit here.
        """
        intent = self._lock_transfer_intent(intent_id)
        if (
            intent is None
            or intent.status != PaymentIntentStatus.REVERSED
            or not (intent.gateway_response or {}).get("reversal_posting_pending")
        ):
            return True
        claim = self._load_claim_for_intent(intent)
        # A retry is a new posting event: it is dated when it is made. It
        # reverses only the journals recorded on this intent.
        when = reversed_at or datetime.now(UTC)
        return self._reverse_posted_entries(intent, claim, when)
