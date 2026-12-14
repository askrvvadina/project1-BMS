from datetime import date, timedelta
from decimal import Decimal

from flask import current_app, request
from sqlalchemy import and_, func, or_

from app import db
from app.models import AuditLog, Branch, User
from app.reporting_dates import utc_midnight


ACTIONS = {
    "user_created": "Создана учётная запись",
    "user_activated": "Учётная запись активирована",
    "user_deactivated": "Учётная запись деактивирована",
    "user_role_changed": "Изменена роль пользователя",
    "user_employee_changed": "Изменена связь учётной записи с сотрудником",
    "employee_created": "Добавлен сотрудник",
    "employee_branch_changed": "Изменён филиал сотрудника",
    "branch_created": "Создан филиал",
    "branch_updated": "Изменены данные филиала",
    "product_created": "Создан товар",
    "product_updated": "Изменены данные товара",
    "product_deleted": "Удалён товар",
    "inventory_assigned": "Товар добавлен на склад филиала",
    "inventory_stock_in": "Товар оприходован на склад",
    "inventory_write_off": "Товар списан со склада",
    "inventory_threshold_changed": "Изменён минимальный остаток",
    "sale_completed": "Оформлена продажа",
    "expense_created": "Создан расход",
    "expense_updated": "Изменён расход",
    "expense_deleted": "Удалён расход",
    "branch_target_changed": "Изменена дневная цель продаж",
}
OBJECT_LABELS = {
    "user": "Учётная запись", "employee": "Сотрудник", "branch": "Филиал",
    "product": "Товар", "inventory": "Складская позиция", "sale": "Продажа",
    "expense": "Расход", "branch_sales_target": "Цель продаж филиала",
}
VALUE_LABELS = {
    "role": "Роль", "is_active": "Активность", "status": "Статус",
    "branch_id": "ID филиала", "employee_id": "ID сотрудника", "product_id": "ID товара",
    "category_id": "ID категории", "purchase_price": "Закупочная цена", "selling_price": "Цена продажи",
    "stock_quantity": "Остаток", "minimum_stock": "Минимальный остаток", "quantity": "Количество",
    "total_amount": "Сумма продажи", "amount_paid": "Оплачено", "item_count": "Позиций в чеке",
    "amount": "Сумма", "date": "Дата", "daily_target": "Дневная цель",
}
VALUE_NAMES = {
    "admin": "Администратор", "manager": "Менеджер", "employee": "Сотрудник",
    "console": "Локальная консоль", "active": "Активен", "inactive": "Неактивен",
}


def audit_values(obj, *fields):
    return {field: getattr(obj, field) for field in fields}


def _safe_values(values):
    if values is None:
        return None
    safe = {}
    for field, value in values.items():
        if field not in VALUE_LABELS:
            raise ValueError(f"Unknown audit field: {field}")
        if isinstance(value, Decimal):
            value = format(value, "f")
        elif isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, str):
            if field not in {"role", "status"} or value not in VALUE_NAMES:
                value = "Другое значение"
        elif value is not None and type(value) not in {int, bool}:
            raise ValueError(f"Unsupported audit value for {field}")
        safe[field] = value
    return safe


def add_audit(actor, action, object_type, object_id, *, branch_id=None, before=None, after=None):
    """Stage an event in the caller's transaction. Only provisioning may lack a BMS actor."""
    db.session.add(AuditLog(
        user_id=actor.id if actor is not None else object_id,
        actor_user_id=actor.id if actor is not None else None,
        actor_name=actor.username if actor is not None else VALUE_NAMES["console"],
        actor_role=(actor.role or "").lower() if actor is not None else "console",
        action=action, object_type=object_type, object_id=object_id, branch_id=branch_id,
        description=ACTIONS[action], before_values=_safe_values(before), after_values=_safe_values(after),
    ))


def log_security_event(event, reason, staff=None):
    # Endpoint names are application-defined. Do not include URLs, headers, or submitted identifiers.
    fields = {
        "security_event": event, "security_reason": reason,
        "security_endpoint": request.endpoint, "security_actor_id": staff.id if staff is not None else None,
    }
    current_app.logger.warning(
        "security_event=%s reason=%s endpoint=%s actor_user_id=%s", *fields.values(), extra=fields,
    )


def _date_filter(value):
    try:
        return date.fromisoformat(value) if len(value) == 10 else None
    except ValueError:
        return None


def _positive_id(value):
    if not (value.isascii() and value.isdecimal() and len(value) <= 19):
        return None
    number = int(value)
    return number if 0 < number <= 2**63 - 1 else None


def recent_business_actions(actor, branch_id, assigned_branch_id=None):
    role = actor.role.lower()
    query = db.session.query(
        AuditLog, Branch.name, User.username,
    ).outerjoin(Branch, AuditLog.branch_id == Branch.id).outerjoin(User, AuditLog.user_id == User.id)
    if role == "admin":
        query = query.filter(AuditLog.action.in_(ACTIONS))
    else:
        query = query.filter(AuditLog.action.in_(
            action for action in ACTIONS if action.startswith(("sale_", "inventory_", "product_", "expense_", "branch_target_"))
        ), AuditLog.branch_id.is_not(None))
        if role == "employee":
            query = query.filter(or_(AuditLog.actor_user_id == actor.id, and_(
                AuditLog.actor_name.is_(None), AuditLog.user_id == actor.id,
            )))
    if branch_id is not None:
        query = query.filter(AuditLog.branch_id == branch_id)
    if assigned_branch_id is not None and assigned_branch_id != branch_id:
        query = query.filter(AuditLog.branch_id == assigned_branch_id)
    return [{
        "description": entry.description or ACTIONS[entry.action],
        "actor": entry.actor_name or username or f"Пользователь #{entry.user_id}",
        "branch": branch_name or (f"Филиал #{entry.branch_id}" if entry.branch_id else "—"),
        "created_at": entry.created_at,
    } for entry, branch_name, username in query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(5)]


def audit_page(args):
    filters = {field: args.get(field, "").strip() for field in ("date_from", "date_to", "user_id", "action", "branch_id")}
    date_from, date_to = (_date_filter(filters[field]) for field in ("date_from", "date_to"))
    user_id, branch_id = (_positive_id(filters[field]) for field in ("user_id", "branch_id"))
    query = db.session.query(AuditLog, Branch.name).outerjoin(Branch, AuditLog.branch_id == Branch.id)
    error = None
    if (filters["date_from"] and date_from is None) or (filters["date_to"] and date_to is None) or (
        date_from and date_to and date_from > date_to
    ):
        error = "Укажите корректный диапазон дат."
        query = query.filter(db.false())
    if date_from and date_from > date.min:
        # SQLite audit rows can use whole seconds or include fractional seconds.
        query = query.filter(AuditLog.created_at >= utc_midnight(date_from).isoformat(" ", timespec="seconds"))
    if date_to and date_to < date.max:
        query = query.filter(AuditLog.created_at < utc_midnight(date_to + timedelta(days=1)).isoformat(" ", timespec="seconds"))
    if filters["user_id"]:
        query = query.filter(or_(AuditLog.actor_user_id == user_id, and_(
            AuditLog.actor_name.is_(None), AuditLog.user_id == user_id,
        )) if user_id else db.false())
    if filters["branch_id"]:
        query = query.filter(AuditLog.branch_id == branch_id if branch_id else db.false())
    if filters["action"]:
        query = query.filter(AuditLog.action == filters["action"] if len(filters["action"]) <= 255 else db.false())

    per_page = 25
    pages = max(1, (query.count() + per_page - 1) // per_page)
    page = min(_positive_id(args.get("page", "")) or 1, pages)
    rows = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).offset((page - 1) * per_page).limit(per_page).all()

    actor_id = db.case((AuditLog.actor_name.is_(None), AuditLog.user_id), else_=AuditLog.actor_user_id)
    actors = db.session.query(actor_id, func.max(AuditLog.actor_name)).filter(actor_id.is_not(None)).group_by(actor_id).order_by(actor_id).all()
    branches = db.session.query(AuditLog.branch_id, Branch.name).outerjoin(Branch, AuditLog.branch_id == Branch.id).filter(
        AuditLog.branch_id.is_not(None),
    ).distinct().order_by(Branch.name, AuditLog.branch_id).all()
    actions = db.session.scalars(db.select(AuditLog.action).distinct().order_by(AuditLog.action)).all()
    return dict(
        rows=rows, page=page, pages=pages, filters=filters, error=error, actors=actors, branches=branches,
        actions=actions, action_labels=ACTIONS, object_labels=OBJECT_LABELS, value_labels=VALUE_LABELS,
        value_names=VALUE_NAMES,
    )
