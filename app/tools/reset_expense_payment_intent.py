"""Reset an expense payment intent for a claim so it can be retried."""

from __future__ import annotations

import argparse
from uuid import UUID

from app.db.session_context import cross_org_session, session_for_org
from app.models.expense.expense_claim import ExpenseClaim
from app.services.finance.payments import PaymentService


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reset the latest outbound expense payment intent for a claim.",
    )
    parser.add_argument(
        "claim_id", help="Expense claim UUID to reset payment intent for"
    )
    parser.add_argument(
        "--reason",
        default=None,
        help="Optional reason stored on intent.gateway_response.manual_revert_reason",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Accepted for compatibility; no effect",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Find and validate reset target without writing to DB",
    )
    args = parser.parse_args()

    claim_id = UUID(args.claim_id)

    # The claim's org isn't known up front and ExpenseClaim lives in the
    # RLS-enforced `expense` schema, so resolve the org under a deliberately
    # cross-tenant session first, then do the real work under a session that
    # primes both tenant layers for that org.
    with cross_org_session() as lookup_db:
        claim = lookup_db.get(ExpenseClaim, claim_id)
        if not claim:
            raise SystemExit(f"Claim {claim_id} not found")
        org_id = claim.organization_id

    with session_for_org(org_id) as db:
        claim = db.get(ExpenseClaim, claim_id)
        if not claim:
            raise SystemExit(f"Claim {claim_id} not found")

        svc = PaymentService(db, claim.organization_id)
        result = svc.reset_expense_payment_intent(
            expense_claim_id=claim_id,
            reason=args.reason,
            force=args.force,
            paystack_config=svc.resolve_transfer_polling_config(),
        )
        intent = result.intent

        if args.dry_run:
            db.rollback()
            print(
                "DRY RUN: payment intent reset validation passed. "
                f"claim={claim.claim_number} intent={intent.intent_id} status={intent.status.value}"
            )
            return

        db.commit()
        print(
            f"Reset complete: claim={claim.claim_number} intent={intent.intent_id} "
            f"status={intent.status.value}"
        )


if __name__ == "__main__":
    main()
