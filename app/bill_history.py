"""Write direct bill changes alongside the financial transaction."""

from uuid import uuid4

from flask import abort, current_app
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError

from .extensions import db
from .models import BillChange

_FIELDS = (
    ("name", "name"),
    ("amount", "amount"),
    ("due_date", "due date"),
    ("category", "category"),
    ("owner", "owner label"),
    ("is_paid", "paid status"),
    ("transfer_account_id", "transfer destination"),
)


def bill_edit_snapshot(bill):
    return tuple(getattr(bill, attribute) for attribute, _ in _FIELDS)


def summarize_bill_edit(before, bill):
    changed = [
        label
        for (attribute, label), previous in zip(_FIELDS, before, strict=True)
        if getattr(bill, attribute) != previous
    ]
    if not changed:
        return "No bill fields changed."
    return "Changed " + ", ".join(changed) + "."


def commit_bill_change(bill, month_id, action, summary):
    # References survive deletions and are independent of reusable database IDs.
    reference = bill.audit_reference or uuid4().hex
    if action != "delete":
        bill.audit_reference = reference

    db.session.add(
        BillChange(
            month_id=month_id,
            actor_user_id=current_user.id,
            bill_reference=reference,
            action=action,
            summary=summary,
        )
    )
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.error("Unable to commit bill change and audit entry.")
        abort(500, description="The bill change could not be saved.")
