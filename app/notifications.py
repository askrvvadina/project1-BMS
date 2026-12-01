"""Low-stock alert lifecycle and staff visibility."""

from datetime import datetime, timezone

from sqlalchemy import literal, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app import db
from app.models import ACTIVE_NOTIFICATION_EVENT, Notification, User


STOCK_NOTIFICATION_ROLES = ("admin", "manager")


def visible_notifications(staff):
    query = Notification.query.filter_by(user_id=staff.id)
    # Operational inventory is network-wide for managers, regardless of the
    # selected branch. Employees do not receive management stock alerts.
    if (staff.role or "").lower() not in STOCK_NOTIFICATION_ROLES:
        query = query.filter(
            Notification.event_key.is_(None),
            Notification.branch_id.is_(None),
            ~Notification.message.startswith("Low stock alert ["),
            ~Notification.message.startswith("Resolved: Low stock alert ["),
        )
    return query


def low_stock_event_key(inventory):
    return f"low_stock:{inventory.branch_id}:{inventory.product_id}"


def resolve_low_stock_notifications(inventory):
    Notification.query.filter_by(event_key=low_stock_event_key(inventory), resolved_at=None).update(
        {"resolved_at": datetime.now(timezone.utc).replace(tzinfo=None)}, synchronize_session=False,
    )


def sync_low_stock_notifications(inventory):
    """Update alerts within the caller's inventory transaction."""
    if inventory.stock_quantity > inventory.minimum_stock:
        resolve_low_stock_notifications(inventory)
        return

    event_key = low_stock_event_key(inventory)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    product = inventory.product
    message = (
        f"Low stock alert [BranchInventory #{inventory.id}]: Product: {product.name[:55]}; "
        f"SKU: {product.sku[:40]}; Branch: {inventory.branch.name[:40]}; "
        f"Current stock: {inventory.stock_quantity}."
    )
    recipients = select(
        User.id, literal(event_key), literal(inventory.branch_id),
        literal(message), literal(False), literal(now),
    ).where(
        User.is_active.is_(True), db.func.lower(User.role).in_(STOCK_NOTIFICATION_ROLES),
    )
    insert = postgres_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    statement = insert(Notification).from_select(
        ["user_id", "event_key", "branch_id", "message", "is_read", "created_at"], recipients,
    )
    db.session.execute(statement.on_conflict_do_update(
        index_elements=[Notification.user_id, Notification.event_key],
        index_where=ACTIVE_NOTIFICATION_EVENT,
        set_={"message": statement.excluded.message},
        where=Notification.message != statement.excluded.message,
    ))
