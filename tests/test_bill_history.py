from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

PASSWORD = "correct-horse-123"


def _workspace(db, username):
    from app.models import Account, Month, User

    owner = User(username=username)
    owner.set_password(PASSWORD)
    db.session.add(owner)
    db.session.flush()
    month = Month(name=f"{username.title()} Month", user_id=owner.id)
    db.session.add(month)
    db.session.flush()
    source = Account(name="Current", month_id=month.id)
    destination = Account(name="Savings", month_id=month.id)
    db.session.add_all([source, destination])
    db.session.commit()
    return SimpleNamespace(owner_id=owner.id, month_id=month.id, source_id=source.id, destination_id=destination.id)


@pytest.fixture
def workspace(db, client):
    workspace = _workspace(db, "alice")
    _sign_in(client, "alice")
    return workspace


def _sign_in(client, username):
    response = client.post("/login", data={"username": username, "password": PASSWORD})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/months")


def _create_transfer(client, workspace, *, name="Rent transfer"):
    return client.post(
        f"/months/{workspace.month_id}",
        data={
            "account_id": workspace.source_id,
            "bill-submit": "Add",
            "bill-name": name,
            "bill-amount": "20.00",
            "bill-owner": "Display label",
            "bill-transfer": "on",
            "bill-is_paid": "on",
            "bill-destination_account": workspace.destination_id,
        },
    )


def _edit_transfer(client, workspace, bill_id):
    return client.post(
        f"/bill/{bill_id}/edit",
        data={
            "name": "Rent transfer",
            "amount": "30.00",
            "owner": "Display label",
            "transfer": "on",
            "is_paid": "on",
            "destination_account": workspace.destination_id,
        },
    )


def test_paid_transfer_history_survives_bill_deletion_and_trash(client, db, workspace):
    from app.models import Bill, BillChange, Income, Month, utc_now

    started_at = utc_now()
    assert _create_transfer(client, workspace).status_code == 302
    bill = db.session.scalars(db.select(Bill)).one()
    bill_id, reference = bill.id, bill.audit_reference
    assert bill.linked_income.account_id == workspace.destination_id
    assert reference in client.get(f"/months/{workspace.month_id}").get_data(as_text=True)

    assert _edit_transfer(client, workspace, bill_id).status_code == 302
    assert db.session.get(Bill, bill_id).linked_income.amount == Decimal("30.00")
    assert client.post(f"/bill/{bill_id}/delete").status_code == 302
    assert db.session.get(Bill, bill_id) is None
    assert db.session.scalars(db.select(Income)).all() == []

    changes = db.session.scalars(db.select(BillChange).order_by(BillChange.id)).all()
    assert [change.action for change in changes] == ["create", "edit", "delete"]
    assert {change.bill_reference for change in changes} == {reference}
    assert {change.actor_user_id for change in changes} == {workspace.owner_id}
    assert changes[1].summary == "Changed amount."
    assert all(started_at <= change.occurred_at <= utc_now() for change in changes)

    history_url = f"/months/{workspace.month_id}/bill-history"
    active_history = client.get(history_url).get_data(as_text=True)
    assert reference in active_history and "Time (UTC)" in active_history
    assert "Display label" not in active_history
    assert client.post(f"/months/{workspace.month_id}/delete").status_code == 302
    assert history_url in client.get("/months/trash").get_data(as_text=True)
    trashed_history = client.get(history_url).get_data(as_text=True)
    assert "Back to Trash" in trashed_history and trashed_history.count(reference) == 3

    token = db.session.get(Month, workspace.month_id).trash_token
    assert client.post(f"/months/trash/{workspace.month_id}/restore", data={"trash_token": token}).status_code == 302
    restored_history = client.get(history_url).get_data(as_text=True)
    assert "Back to Month" in restored_history and restored_history.count(reference) == 3


@pytest.mark.parametrize("action", ["create", "edit", "delete"])
def test_audit_write_failure_rolls_back_bill_and_linked_income(client, db, workspace, action):
    from app.models import Bill, BillChange, Income

    bill_id = None
    if action != "create":
        assert _create_transfer(client, workspace).status_code == 302
        bill_id = db.session.scalars(db.select(Bill.id)).one()

    def fail_audit_insert(_mapper, _connection, _record):
        raise IntegrityError("audit insert", {}, RuntimeError("simulated write failure"))

    event.listen(BillChange, "before_insert", fail_audit_insert)
    try:
        if action == "create":
            response = _create_transfer(client, workspace)
        elif action == "edit":
            response = _edit_transfer(client, workspace, bill_id)
        else:
            response = client.post(f"/bill/{bill_id}/delete")
    finally:
        event.remove(BillChange, "before_insert", fail_audit_insert)

    assert response.status_code == 500
    assert "The bill change could not be saved." in response.get_data(as_text=True)
    if action == "create":
        assert db.session.scalars(db.select(Bill)).all() == []
        assert db.session.scalars(db.select(Income)).all() == []
        assert db.session.scalars(db.select(BillChange)).all() == []
    else:
        bill = db.session.get(Bill, bill_id)
        assert bill.amount == bill.linked_income.amount == Decimal("20.00")
        assert db.session.scalars(db.select(BillChange)).one().action == "create"


def test_bill_history_is_visible_only_to_the_workspace_owner(app, client, db, workspace):
    from app.models import BillChange

    other_workspace = _workspace(db, "bob")
    other_client = app.test_client()
    assert _create_transfer(client, workspace).status_code == 302
    # Flask-Login caches the current user on the application context's g object.
    with app.app_context():
        _sign_in(other_client, "bob")
        assert _create_transfer(other_client, other_workspace).status_code == 302
    owner_history = f"/months/{workspace.month_id}/bill-history"
    other_history = f"/months/{other_workspace.month_id}/bill-history"
    owner_row, other_row = db.session.scalars(db.select(BillChange).order_by(BillChange.id)).all()

    visible_history = client.get(owner_history)
    assert visible_history.status_code == 200
    assert owner_row.bill_reference in visible_history.get_data(as_text=True)
    assert other_row.bill_reference not in visible_history.get_data(as_text=True)
    assert client.get(other_history).status_code == 404
    with app.app_context():
        assert other_client.get(owner_history).status_code == 404


def test_legacy_bill_reference_survives_deletion_without_reuse(client, db, workspace):
    from app.models import Bill, BillChange

    legacy_bill = Bill(account_id=workspace.source_id, name="Legacy bill", amount=Decimal("10.00"))
    db.session.add(legacy_bill)
    db.session.commit()
    bill_id = legacy_bill.id
    assert legacy_bill.audit_reference is None

    assert _edit_transfer(client, workspace, bill_id).status_code == 302
    reference = db.session.get(Bill, bill_id).audit_reference
    assert reference
    assert client.post(f"/bill/{bill_id}/delete").status_code == 302
    assert _create_transfer(client, workspace).status_code == 302
    new_bill = db.session.scalars(db.select(Bill)).one()
    assert new_bill.id == bill_id  # SQLite can reuse the ordinary row ID.
    assert new_bill.audit_reference != reference

    changes = db.session.scalars(db.select(BillChange).order_by(BillChange.id)).all()
    assert [change.bill_reference for change in changes] == [reference, reference, new_bill.audit_reference]


def test_bill_history_paginates_newest_first(client, db, workspace):
    from app.models import BillChange

    for index in range(26):
        assert _create_transfer(client, workspace, name=f"Transfer {index + 1}").status_code == 302

    references = db.session.scalars(db.select(BillChange.bill_reference).order_by(BillChange.id)).all()
    history_url = f"/months/{workspace.month_id}/bill-history"
    first_page = client.get(history_url).get_data(as_text=True)
    second_page = client.get(f"{history_url}?page=2").get_data(as_text=True)
    assert first_page.count("Created bill.") == 25 and references[-1] in first_page
    assert second_page.count("Created bill.") == 1 and references[0] in second_page
