import os
import re
import hmac
import hashlib
import json
import ipaddress
import secrets
import socket
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urlsplit

import click
from flask import Flask, abort, current_app, flash, jsonify, make_response, redirect, render_template, request, send_file, session, url_for
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

from app.guest_loyalty import (
    checkout_claim_token,
    hash_claim_token,
    make_claim_qr_data_uri,
)
from app.loyalty import calculate_earned_points, calculate_redemption_limit
from app.reporting_dates import (
    ReportingDateError, business_datetime, business_today, parse_reporting_period,
    sale_date_conditions,
)
from app.financial import (
    calculate_branch_performance,
    calculate_category_sales,
    calculate_daily_sales_revenue,
    calculate_financial_summary,
    calculate_low_stock,
    calculate_monthly_sales_revenue,
    calculate_top_products,
)


db = SQLAlchemy()

from app.sales_targets import (
    calculate_branch_target_progress,
    update_branch_sales_targets,
)
from app.audit import add_audit, audit_page, audit_values, log_security_event, recent_business_actions


def discover_local_ipv4():
    candidates = []
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("192.0.2.1", 9))
        candidates.append(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass

    try:
        _, _, resolved_addresses = socket.gethostbyname_ex(socket.gethostname())
        candidates.extend(resolved_addresses)
    except (OSError, socket.gaierror):
        pass

    for candidate in candidates:
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv4Address) and address.is_private and not address.is_loopback:
            return str(address)
    return None


STAFF_ROLES = ("admin", "manager", "employee")
MIN_PASSWORD_LENGTH = 8
STAFF_IDENTIFIER_MAX_LENGTH = 254
STAFF_PASSWORD_MAX_LENGTH = 1024
STAFF_LOGIN_BODY_LIMIT = 16 * 1024
STAFF_WRITE_BODY_LIMIT = 128 * 1024
MAX_RECORD_ID = 2**63 - 1
MAX_MONEY_AMOUNT = Decimal("99999999.99")
MAX_CART_ITEMS = 100
MAX_STOCK_QUANTITY = 1_000_000
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# The portal and AI Assistant validate their own tokens. Guest claim validation
# uses its claim token without staff credentials, and staff registration is closed.
STAFF_CSRF_EXCLUDED_ENDPOINTS = {
    "ai_assistant", "ai_chat_collection", "ai_chat", "customer_portal_register", "customer_portal_login",
    "customer_portal_logout", "customer_portal_claim", "guest_loyalty_claim_validate", "register",
}


def parse_record_id(value):
    record_id = int(value)
    if not 1 <= record_id <= MAX_RECORD_ID:
        raise ValueError("Record ID is out of range.")
    return record_id


def optional_record_id(value):
    try:
        return parse_record_id(value)
    except (TypeError, ValueError):
        return None


def _production_secret_key():
    key = os.environ.get("BMS_SECRET_KEY", "")
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if (
        len(key) < 32
        or len(set(key.lower())) < 12
        or not key.isprintable()
        or any(char.isspace() for char in key)
        or re.fullmatch(r"(.+?)\1+", key.lower())
        or any(placeholder in normalized for placeholder in (
            "changeme", "replaceme", "devsecret", "developmentsecret",
            "defaultsecret", "examplesecret", "yoursecret", "yourkeyhere",
            "0123456789", "abcdefghijklmnopqrstuvwxyz",
        ))
    ):
        raise ValueError("BMS_SECRET_KEY must be set to a strong, randomly generated value in production.")
    return key


def _staff_session_matches(staff):
    return (
        staff is not None and staff.is_active and bool(staff.session_version)
        and staff.session_version == session.get("staff_session_version")
    )


def _current_staff():
    if "bms.staff" not in request.environ:
        from app.models import User

        request.environ["bms.staff"] = None
        user_id = session.get("user_id")
        if type(user_id) is int and 0 < user_id <= 0x7FFFFFFFFFFFFFFF and session.get("staff_session_version"):
            # Keep authorization reads outside the ORM unit of work. Checkout
            # opens its own transaction and rechecks the session under its lock.
            with db.engine.connect() as connection:
                staff = connection.execute(
                    select(User.id, User.username, User.role, User.is_active, User.session_version)
                    .where(User.id == user_id)
                ).one_or_none()
            if _staff_session_matches(staff):
                request.environ["bms.staff"] = staff
                role = (staff.role or "").lower()
                if session.get("role") != role:
                    session.pop("ai_csrf_token", None)
                    session["role"] = role
                if session.get("username") != staff.username:
                    session["username"] = staff.username
        if request.environ["bms.staff"] is None:
            for key in (
                "user_id", "role", "username", "staff_session_version",
                "management_branch_id", "ai_csrf_token", "staff_csrf_token",
            ):
                session.pop(key, None)
    return request.environ["bms.staff"]


def _staff_login_required_response():
    log_security_event("access_denied", "staff_session_required")
    if request.is_json:
        return jsonify(error="Войдите, чтобы продолжить."), 401
    flash("Войдите, чтобы продолжить.", "error")
    return redirect(url_for("login"))


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if _current_staff() is None:
            return _staff_login_required_response()
        return view(*args, **kwargs)

    return wrapped_view


def role_required(*allowed_roles):
    allowed = {role.lower() for role in allowed_roles}

    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            staff = _current_staff()
            if staff is None:
                return _staff_login_required_response()
            if (staff.role or "").lower() not in allowed:
                if request.is_json:
                    return jsonify(error="Недостаточно прав доступа."), 403
                return render_template("403.html", requested_path=request.path), 403
            return view(*args, **kwargs)

        return wrapped_view

    return decorator


def create_app(config=None):
    app = Flask(__name__, template_folder="../templates", static_folder="../static")

    app.config["SECRET_KEY"] = os.environ.get("BMS_SECRET_KEY")
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
        "BMS_DATABASE_URI",
        "sqlite:///bms.db",
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"hide_parameters": True}
    app.config["PUBLIC_BASE_URL"] = os.environ.get("BMS_PUBLIC_BASE_URL")
    app.config["ENVIRONMENT"] = os.environ.get("BMS_ENV", "development").strip().lower()
    app.config["LOYALTY_CLAIM_TTL_DAYS"] = int(
        os.environ.get("BMS_LOYALTY_CLAIM_TTL_DAYS", "7")
    )
    app.config["LOYALTY_CLAIM_RATE_LIMIT"] = 20
    app.config["LOYALTY_CLAIM_RATE_WINDOW"] = 60
    app.config["CUSTOMER_AUTH_RATE_LIMIT"] = 5
    app.config["CUSTOMER_AUTH_RATE_WINDOW"] = 900
    app.config["STAFF_AUTH_RATE_LIMIT"] = 5
    app.config["STAFF_AUTH_IP_RATE_LIMIT"] = 30
    app.config["STAFF_AUTH_RATE_WINDOW"] = 900
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=14)

    if config is not None:
        app.config.update(config)
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {**app.config["SQLALCHEMY_ENGINE_OPTIONS"], "hide_parameters": True}

    public_base_url = app.config["PUBLIC_BASE_URL"]
    if public_base_url:
        if not isinstance(public_base_url, str):
            raise ValueError("PUBLIC_BASE_URL must be an HTTPS URL.")
        parsed_public_url = urlsplit(public_base_url)
        hostname = (parsed_public_url.hostname or "").lower()
        try:
            parsed_public_url.port
        except ValueError as error:
            raise ValueError("PUBLIC_BASE_URL must be a valid HTTPS URL.") from error
        try:
            parsed_ip = ipaddress.ip_address(hostname)
        except ValueError:
            parsed_ip = None
        if (
            parsed_public_url.scheme.lower() != "https"
            or not parsed_public_url.netloc
            or not hostname
            or parsed_public_url.username is not None
            or parsed_public_url.password is not None
            or parsed_public_url.path not in {"", "/"}
            or parsed_public_url.query
            or parsed_public_url.fragment
            or hostname == "localhost"
            or hostname.endswith(".localhost")
            or (
                parsed_ip is not None
                and (parsed_ip.is_loopback or parsed_ip.is_unspecified)
            )
        ):
            raise ValueError(
                "PUBLIC_BASE_URL must be a reachable HTTPS URL, not localhost."
            )
        app.config["PUBLIC_BASE_URL"] = public_base_url.rstrip("/")

    if app.config["ENVIRONMENT"] == "production" and not app.config["PUBLIC_BASE_URL"]:
        raise ValueError("PUBLIC_BASE_URL must be configured in production.")
    if app.config["ENVIRONMENT"] == "production":
        app.config["SECRET_KEY"] = _production_secret_key()
    elif not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = secrets.token_urlsafe(48)

    if config is None or "SESSION_COOKIE_SECURE" not in config:
        secure_cookie_setting = os.environ.get("BMS_SESSION_COOKIE_SECURE")
        if secure_cookie_setting is None:
            app.config["SESSION_COOKIE_SECURE"] = (
                bool(app.config["PUBLIC_BASE_URL"])
                or app.config["ENVIRONMENT"] == "production"
            )
        elif secure_cookie_setting.strip().lower() in {"1", "true", "yes", "on"}:
            app.config["SESSION_COOKIE_SECURE"] = True
        elif secure_cookie_setting.strip().lower() in {"0", "false", "no", "off"}:
            app.config["SESSION_COOKIE_SECURE"] = False
        else:
            raise ValueError("BMS_SESSION_COOKIE_SECURE must be a boolean value.")
    if (
        app.config["PUBLIC_BASE_URL"]
        and not app.config["SESSION_COOKIE_SECURE"]
        and not app.config["TESTING"]
    ):
        raise ValueError(
            "SESSION_COOKIE_SECURE cannot be disabled when PUBLIC_BASE_URL is set."
        )

    claim_ttl_days = app.config["LOYALTY_CLAIM_TTL_DAYS"]
    if type(claim_ttl_days) is not int or claim_ttl_days < 1:
        raise ValueError("LOYALTY_CLAIM_TTL_DAYS must be a positive integer.")
    for setting in (
        "LOYALTY_CLAIM_RATE_LIMIT",
        "LOYALTY_CLAIM_RATE_WINDOW",
        "CUSTOMER_AUTH_RATE_LIMIT",
        "CUSTOMER_AUTH_RATE_WINDOW",
        "STAFF_AUTH_RATE_LIMIT",
        "STAFF_AUTH_IP_RATE_LIMIT",
        "STAFF_AUTH_RATE_WINDOW",
    ):
        if type(app.config[setting]) is not int or app.config[setting] < 1:
            raise ValueError(f"{setting} must be a positive integer.")

    db.init_app(app)
    app.add_template_filter(business_datetime, "business_datetime")

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("403.html", requested_path=request.path), 403

    @app.errorhandler(413)
    def request_too_large(error):
        if request.is_json:
            return jsonify(error="Запрос слишком большой."), 413
        return error

    @app.after_request
    def log_staff_access_denials(response):
        endpoint = request.endpoint or ""
        if response.status_code == 403 and endpoint and endpoint != "static" and not endpoint.startswith(
            ("customer_portal_", "guest_loyalty_claim_"),
        ):
            log_security_event("access_denied", "forbidden", request.environ.get("bms.staff"))
        return response

    def staff_csrf_token():
        token = session.get("staff_csrf_token")
        if not isinstance(token, str):
            token = secrets.token_urlsafe(32)
            session["staff_csrf_token"] = token
        return token

    @app.context_processor
    def staff_csrf_template_context():
        return {"staff_csrf_token": staff_csrf_token}

    @app.before_request
    def protect_staff_writes():
        endpoint = request.endpoint
        if any(type(value) is int and not 1 <= value <= MAX_RECORD_ID for value in (request.view_args or {}).values()):
            abort(404)
        if request.method not in UNSAFE_METHODS or endpoint is None:
            return None

        auth_form = endpoint in {"login", "customer_portal_login", "customer_portal_register"}
        limit = STAFF_LOGIN_BODY_LIMIT if auth_form else STAFF_WRITE_BODY_LIMIT
        request.max_content_length = limit
        if request.content_length is not None and request.content_length > limit:
            abort(413)
        if endpoint in STAFF_CSRF_EXCLUDED_ENDPOINTS:
            return None
        if endpoint != "login" and _current_staff() is None:
            return _staff_login_required_response()

        expected = session.get("staff_csrf_token")
        submitted = request.headers.get("X-CSRF-Token")
        if submitted is None and not request.is_json:
            submitted = request.form.get("csrf_token")
        if isinstance(expected, str) and expected and isinstance(submitted, str) and hmac.compare_digest(
            expected.encode(), submitted.encode(),
        ):
            return None

        message = "Не удалось подтвердить запрос. Обновите страницу и попробуйте снова."
        if request.is_json:
            return jsonify(error=message), 403
        return render_template("403.html", csrf_error=message), 403

    from app import models
    from app.notifications import resolve_low_stock_notifications, sync_low_stock_notifications, visible_notifications
    from app.ai_assistant import register_ai_assistant

    def audit(action, object_type, obj, **details):
        add_audit(_current_staff(), action, object_type, obj.id, **details)

    register_ai_assistant(app)

    dummy_auth_password_hash = generate_password_hash(
        secrets.token_urlsafe(32)
    )
    claim_rate_buckets = {}
    claim_rate_lock = threading.Lock()
    customer_auth_rate_buckets = {}
    customer_auth_rate_lock = threading.Lock()
    staff_auth_rate_buckets = {}
    staff_auth_rate_lock = threading.Lock()

    class PortalClaimError(ValueError):
        pass

    def auth_rate_limited(buckets, lock, scope, value, limit, window):
        now = time.monotonic()
        key = hashlib.sha256(
            f"{request.remote_addr or 'unknown'}:{scope}:{value}".encode("utf-8")
        ).hexdigest()
        with lock:
            if key not in buckets and len(buckets) >= 10000:
                stale_before = now - window
                for old_key, (started_at, _) in tuple(buckets.items()):
                    if started_at < stale_before:
                        del buckets[old_key]
                if len(buckets) >= 10000:
                    return True
            started_at, attempts = buckets.get(key, (now, 0))
            if now - started_at >= window:
                started_at, attempts = now, 0
            if attempts >= limit:
                return True
            buckets[key] = (started_at, attempts + 1)
        return False

    def customer_auth_rate_limited(scope, value):
        return auth_rate_limited(
            customer_auth_rate_buckets, customer_auth_rate_lock, scope, value,
            app.config["CUSTOMER_AUTH_RATE_LIMIT"], app.config["CUSTOMER_AUTH_RATE_WINDOW"],
        )

    def staff_auth_rate_limited(identifier):
        window = app.config["STAFF_AUTH_RATE_WINDOW"]
        return auth_rate_limited(
            staff_auth_rate_buckets, staff_auth_rate_lock, "ip", "",
            app.config["STAFF_AUTH_IP_RATE_LIMIT"], window,
        ) or auth_rate_limited(
            staff_auth_rate_buckets, staff_auth_rate_lock, "login", identifier,
            app.config["STAFF_AUTH_RATE_LIMIT"], window,
        )

    def normalize_customer_phone(value):
        if not isinstance(value, str) or len(value) > 30:
            return None
        if re.fullmatch(r"\+?[\s(]*[0-9][0-9\s().-]*[0-9]", value) is None:
            return None
        digits = re.sub(r"\D", "", value)
        return digits if 7 <= len(digits) <= 15 else None

    def find_customer_by_phone(phone_digits):
        for customer_id, phone in models.Customer.query.with_entities(
            models.Customer.id,
            models.Customer.phone,
        ).filter(models.Customer.phone.isnot(None)):
            if phone and re.sub(r"\D", "", phone) == phone_digits:
                return db.session.get(models.Customer, customer_id)
        return None

    def portal_csrf_token():
        token = session.get("portal_csrf_token")
        if not isinstance(token, str):
            token = secrets.token_urlsafe(32)
            session["portal_csrf_token"] = token
        return token

    def valid_portal_csrf():
        expected = session.get("portal_csrf_token")
        submitted = request.form.get("csrf_token", "")
        return (
            isinstance(expected, str)
            and isinstance(submitted, str)
            and hmac.compare_digest(expected.encode(), submitted.encode())
        )

    def portal_customer_conditions():
        customer_id = session.get("customer_id")
        version = session.get("customer_session_version")
        if type(customer_id) is not int or not 1 <= customer_id <= MAX_RECORD_ID or not isinstance(version, str) or not version:
            return (db.false(),)
        return (
            models.Customer.id == customer_id, models.Customer.portal_session_version == version,
            models.Customer.password_hash.is_not(None), models.Customer.password_hash != "",
        )

    def clear_portal_session():
        for key in ("customer_id", "customer_session_version", "portal_csrf_token"):
            session.pop(key, None)

    def portal_session_is_current():
        if "customer_id" not in session:
            return False
        # Keep the authorization read outside the unit of work used to redeem a claim.
        with db.engine.connect() as connection:
            valid = connection.scalar(select(models.Customer.id).where(*portal_customer_conditions())) is not None
        if not valid:
            clear_portal_session()
        return valid

    def current_portal_customer():
        return db.session.scalar(select(models.Customer).where(*portal_customer_conditions()))

    def customer_login_required(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if not portal_session_is_current():
                return redirect(url_for("customer_portal_login"))
            return view(*args, **kwargs)

        return wrapped_view

    @app.context_processor
    def customer_portal_template_context():
        return {"portal_csrf_token": portal_csrf_token}

    def claim_validation_rate_limited():
        now = time.monotonic()
        client_key = request.remote_addr or "unknown"
        rate_limit = app.config["LOYALTY_CLAIM_RATE_LIMIT"]
        rate_window = app.config["LOYALTY_CLAIM_RATE_WINDOW"]
        with claim_rate_lock:
            if client_key not in claim_rate_buckets and len(claim_rate_buckets) >= 10000:
                stale_before = now - rate_window
                for key, (start, _) in tuple(claim_rate_buckets.items()):
                    if start < stale_before:
                        del claim_rate_buckets[key]
                if len(claim_rate_buckets) >= 10000:
                    return True
            bucket_start, attempts = claim_rate_buckets.get(
                client_key,
                (now, 0),
            )
            if now - bucket_start >= rate_window:
                bucket_start, attempts = now, 0
            if attempts >= rate_limit:
                return True
            claim_rate_buckets[client_key] = (bucket_start, attempts + 1)
            if len(claim_rate_buckets) > 10000:
                stale_before = now - rate_window
                for key, (start, _) in tuple(claim_rate_buckets.items()):
                    if start < stale_before:
                        del claim_rate_buckets[key]
        return False

    def resolve_guest_claim_base_url():
        configured_url = app.config.get("PUBLIC_BASE_URL")
        if configured_url:
            return configured_url.rstrip("/")
        if app.config.get("ENVIRONMENT") == "production":
            return None

        request_host = urlsplit(request.host_url)
        hostname = (request_host.hostname or "").lower()
        try:
            parsed_ip = ipaddress.ip_address(hostname)
        except ValueError:
            parsed_ip = None
        is_loopback = hostname == "localhost" or hostname.endswith(".localhost")
        if parsed_ip is not None:
            is_loopback = parsed_ip.is_loopback or parsed_ip.is_unspecified
        if request_host.scheme == "http" and hostname and not is_loopback:
            return request.host_url.rstrip("/")
        if request_host.scheme == "http" and is_loopback:
            local_ipv4 = discover_local_ipv4()
            if local_ipv4:
                port = f":{request_host.port}" if request_host.port else ""
                return f"http://{local_ipv4}{port}"
        return None

    def resolve_management_branch(explicit_branch_id=None, *, branches=None):
        if branches is None:
            branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        branches_by_id = {branch.id: branch for branch in branches}
        has_explicit_branch = (
            explicit_branch_id is not None
            and str(explicit_branch_id).strip() != ""
        )
        invalid_explicit_branch = False

        if has_explicit_branch:
            try:
                parsed_branch_id = parse_record_id(str(explicit_branch_id).strip())
            except ValueError:
                parsed_branch_id = -1

            selected_branch = branches_by_id.get(parsed_branch_id)
            if selected_branch is not None:
                session["management_branch_id"] = selected_branch.id
                return selected_branch, False
            invalid_explicit_branch = True

        stored_branch_id = session.get("management_branch_id")
        if stored_branch_id is not None:
            try:
                parsed_stored_branch_id = parse_record_id(stored_branch_id)
            except (TypeError, ValueError):
                parsed_stored_branch_id = -1

            stored_branch = branches_by_id.get(parsed_stored_branch_id)
            if stored_branch is not None:
                return stored_branch, invalid_explicit_branch
            session.pop("management_branch_id", None)

        return (branches[0] if branches else None), invalid_explicit_branch

    @app.context_processor
    def notification_context():
        staff = _current_staff() if session.get("user_id") else None
        unread_notification_count = visible_notifications(staff).filter_by(is_read=False).count() if staff else 0
        return {"unread_notification_count": unread_notification_count}

    def product_form_options():
        return {
            "categories": models.Category.query.order_by(models.Category.name.asc()).all(),
            "branches": models.Branch.query.order_by(models.Branch.name.asc()).all(),
        }

    def validate_product_form(form_data, current_product_id=None):
        errors = []
        name = form_data["name"]
        sku = form_data["sku"]

        if not name:
            errors.append("Укажите название товара.")
        elif len(name) > 120:
            errors.append("Название товара не должно превышать 120 символов.")

        if not sku:
            errors.append("Укажите артикул.")
        elif len(sku) > 100:
            errors.append("Артикул не должен превышать 100 символов.")
        else:
            duplicate_query = models.Product.query.filter(
                db.func.lower(models.Product.sku) == sku.lower()
            )
            if current_product_id is not None:
                duplicate_query = duplicate_query.filter(
                    models.Product.id != current_product_id
                )
            if duplicate_query.first() is not None:
                errors.append("Товар с таким артикулом уже существует.")

        category = None
        try:
            category_id = parse_record_id(form_data["category_id"])
            category = models.Category.query.filter_by(id=category_id).first()
        except ValueError:
            category = None
        if category is None:
            errors.append("Выберите существующую категорию.")

        branch = None
        try:
            branch_id = parse_record_id(form_data["branch_id"])
            branch = models.Branch.query.filter_by(id=branch_id).first()
        except ValueError:
            branch = None
        if branch is None:
            errors.append("Выберите существующий филиал.")

        prices = {}
        for field, label in (
            ("purchase_price", "Закупочная цена"),
            ("selling_price", "Цена продажи"),
        ):
            try:
                value = Decimal(form_data[field])
                if not value.is_finite() or not 0 <= value <= MAX_MONEY_AMOUNT:
                    raise InvalidOperation
                prices[field] = value
            except InvalidOperation:
                errors.append(f"Поле «{label}» должно содержать корректное неотрицательное число.")

        quantities = {}
        quantity_fields = [("minimum_stock", "Минимальный остаток")]
        if current_product_id is None:
            quantity_fields.insert(0, ("stock_quantity", "Количество на складе"))

        for field, label in quantity_fields:
            try:
                value = int(form_data[field])
                if not 0 <= value <= MAX_STOCK_QUANTITY:
                    raise ValueError
                quantities[field] = value
            except ValueError:
                errors.append(f"Поле «{label}» должно содержать целое число от 0 до {MAX_STOCK_QUANTITY}.")

        for error in errors:
            flash(error, "error")

        if errors:
            return None

        product_data = {
            "name": name,
            "sku": sku,
            "category_id": category.id,
            "branch_id": branch.id,
            "purchase_price": prices["purchase_price"],
            "selling_price": prices["selling_price"],
            "minimum_stock": quantities["minimum_stock"],
        }
        if current_product_id is None:
            product_data["stock_quantity"] = quantities["stock_quantity"]

        return product_data

    def validate_customer_form(form_data, current_customer_id=None):
        errors = []
        name = form_data["name"]
        phone = form_data["phone"]
        email = form_data["email"]

        if not name:
            errors.append("Укажите имя клиента.")
        elif len(name) > 120:
            errors.append("Имя клиента не должно превышать 120 символов.")

        phone_digits = re.sub(r"\D", "", phone)
        if not phone:
            errors.append("Укажите номер телефона.")
        elif len(phone) > 30 or not re.fullmatch(
            r"\+?[\s(]*[0-9][0-9\s().-]*[0-9]",
            phone,
        ):
            errors.append("Укажите корректный номер телефона.")
        elif not 7 <= len(phone_digits) <= 15:
            errors.append("Номер телефона должен содержать от 7 до 15 цифр.")

        if email:
            email_pattern = (
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
                r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
            )
            if len(email) > 120 or re.fullmatch(email_pattern, email) is None:
                errors.append("Укажите корректный адрес электронной почты.")

        current_customer = (
            db.session.get(models.Customer, current_customer_id)
            if current_customer_id is not None
            else None
        )
        current_phone_is_unchanged = (
            current_customer is not None
            and current_customer.phone is not None
            and re.sub(r"\D", "", current_customer.phone) == phone_digits
        )
        if phone and not errors and not current_phone_is_unchanged:
            normalized_phone = phone_digits
            existing_customers = models.Customer.query.with_entities(
                models.Customer.id,
                models.Customer.phone,
            ).filter(models.Customer.phone.isnot(None))
            for customer_id, existing_phone in existing_customers:
                if customer_id == current_customer_id or not existing_phone:
                    continue
                existing_digits = re.sub(r"\D", "", existing_phone)
                if existing_digits and existing_digits == normalized_phone:
                    errors.append(
                        "Клиент с таким номером телефона уже существует."
                    )
                    break

        if errors:
            for error in errors:
                flash(error, "error")
            return None

        return {
            "name": name,
            "phone": (
                current_customer.phone
                if current_phone_is_unchanged
                else f"+{phone_digits}"
            ),
            "email": email or None,
        }

    def cli_admin(actor_id):
        actor = db.session.get(models.User, actor_id)
        if actor is None or not actor.is_active or (actor.role or "").lower() != "admin":
            raise click.ClickException("Actor must be an active administrator.")
        return actor

    @app.cli.command("create-admin")
    @click.option("--role", type=click.Choice(STAFF_ROLES), default="admin", show_default=True,
                  help="Role for the new staff account.")
    @click.option("--actor-id", type=click.IntRange(1, 2**63 - 1), help="Active administrator authorizing provisioning.")
    def create_admin(role, actor_id):
        actor = cli_admin(actor_id) if actor_id is not None else None
        username = click.prompt("Username", default="", show_default=False)
        email = click.prompt("Email", default="", show_default=False)
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)

        if not username or not username.strip():
            raise click.ClickException("Username is required.")

        if not email or not email.strip():
            raise click.ClickException("Email is required.")

        if len(username.strip()) > 80 or len(email.strip()) > 120:
            raise click.ClickException("Username or email is too long.")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise click.ClickException(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")
        if len(password) > STAFF_PASSWORD_MAX_LENGTH:
            raise click.ClickException("Password is too long.")

        if models.User.query.filter(db.func.lower(models.User.username) == username.strip().lower()).first():
            raise click.ClickException("Username already exists.")

        if models.User.query.filter(db.func.lower(models.User.email) == email.strip().lower()).first():
            raise click.ClickException("Email already exists.")

        staff_user = models.User(
            username=username.strip(),
            email=email.strip().lower(),
            password_hash=generate_password_hash(password),
            role=role,
            is_active=True,
        )

        try:
            db.session.add(staff_user)
            db.session.flush()
            add_audit(actor, "user_created", "user", staff_user.id, after=audit_values(staff_user, "role", "is_active"))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            raise click.ClickException("Could not create the staff account and its audit record.") from None
        click.echo(f"{role.title()} account '{staff_user.username}' created successfully.")

    @app.cli.command("set-staff-role")
    @click.argument("user_id", type=click.IntRange(1, 2**63 - 1))
    @click.argument("role", type=click.Choice(STAFF_ROLES))
    @click.option("--actor-id", required=True, type=click.IntRange(1, 2**63 - 1), help="Active administrator authorizing the change.")
    def set_staff_role(user_id, role, actor_id):
        actor = cli_admin(actor_id)
        target = db.session.get(models.User, user_id)
        if target is None:
            raise click.ClickException("Staff account does not exist.")
        if actor.id == target.id and role != "admin":
            raise click.ClickException("Administrators cannot demote their own account.")
        if (target.role or "").lower() == role:
            click.echo("The staff account already has this role.")
            return
        before = {"role": (target.role or "").lower()}
        branch_id = target.employee.branch_id if target.employee else None
        target.role = role
        add_audit(actor, "user_role_changed", "user", target.id, branch_id=branch_id, before=before, after={"role": role})
        db.session.commit()
        click.echo("Staff role updated.")

    def dashboard_reporting_period():
        today = business_today()
        default_start = today.replace(day=1) - timedelta(days=334)
        start_value = request.args.get("start_date", default_start.isoformat()).strip()
        end_value = request.args.get("end_date", today.isoformat()).strip()
        try:
            date_from, date_to = parse_reporting_period(
                start_value or default_start.isoformat(), end_value or today.isoformat(),
            )
        except ReportingDateError as error:
            flash(f"Некорректный диапазон дат. {error.localized} Показан период по умолчанию.", "error")
            return today, default_start, today, start_value, end_value
        return today, date_from, date_to, date_from.isoformat(), date_to.isoformat()

    @app.route("/")
    @login_required
    @role_required("admin", "manager", "employee")
    def home():
        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        role = (user.role or "").lower()
        branch_id = None
        branch_options = []
        if role == "employee":
            branch_id = models.resolve_employee_branch_id(user)
            if branch_id is None:
                return render_template("403.html", requested_path=request.path), 403
            assigned_branch = db.session.get(models.Branch, branch_id)
            branch_options = [assigned_branch] if assigned_branch is not None else []
            if assigned_branch is None:
                return render_template("403.html", requested_path=request.path), 403
        else:
            branch_options = models.Branch.query.order_by(models.Branch.name.asc()).all()
            branch_value = request.args.get("branch_id", "").strip()
            if branch_value:
                try:
                    requested_branch_id = parse_record_id(branch_value)
                except (TypeError, ValueError):
                    requested_branch_id = None
                selected_branch = (
                    db.session.get(models.Branch, requested_branch_id)
                    if requested_branch_id is not None else None
                )
                if selected_branch is None:
                    flash("Выбранный филиал не найден.", "error")
                else:
                    branch_id = selected_branch.id

        today, date_from, date_to, start_value, end_value = dashboard_reporting_period()

        chart_start_date = date_from
        chart_end_date = date_to
        if "start_date" not in request.args and "end_date" not in request.args:
            chart_end_date = today
            chart_start_date = today - timedelta(days=29)

        financial_summary = calculate_financial_summary(
            date_from=date_from, date_to=date_to, branch_id=branch_id
        )
        # Inventory assignments have no active flag. A current row, including
        # one with zero stock, is the same catalog position the POS displays.
        products_query = db.session.query(db.func.count(db.distinct(models.BranchInventory.product_id))).select_from(
            models.BranchInventory,
        ).join(
            models.Product, models.Product.id == models.BranchInventory.product_id,
        )
        employees_query = models.Employee.query.filter(
            db.func.lower(models.Employee.status) == "active"
        )
        if branch_id is not None:
            products_query = products_query.filter(models.BranchInventory.branch_id == branch_id)
            employees_query = employees_query.filter(models.Employee.branch_id == branch_id)

        dashboard = {
            "actual_paid_sales": financial_summary["actual_paid_sales"],
            "sales_count": financial_summary["sales_count"],
            "active_products": products_query.scalar(),
            "active_employees": employees_query.count(),
            "total_expenses": financial_summary["total_expenses"],
            "operational_difference": financial_summary["operational_difference"],
        }
        daily_sales = calculate_daily_sales_revenue(start_date=chart_start_date, end_date=chart_end_date, branch_id=branch_id)
        monthly_chart_start = None
        if "start_date" in request.args or "end_date" in request.args:
            monthly_chart_start = date_from
        monthly_sales = calculate_monthly_sales_revenue(start_date=monthly_chart_start, end_date=chart_end_date, branch_id=branch_id)
        top_products = calculate_top_products(branch_id=branch_id, date_from=date_from, date_to=date_to)
        category_sales = calculate_category_sales(branch_id=branch_id, date_from=date_from, date_to=date_to)
        category_chart = [
            {
                "category_name": row["category_name"],
                "gross_sales": float(row["gross_sales"]),
            }
            for row in category_sales
        ]
        low_stock = calculate_low_stock(branch_id=branch_id)
        manager_linked = role == "manager" and user.employee_id is not None
        manager_employee = user.employee if manager_linked else None
        manager_branch = manager_employee.branch_id if manager_employee and manager_employee.status == "active" else None
        activity = (
            [] if manager_linked and not any(branch.id == manager_branch for branch in branch_options)
            else recent_business_actions(user, branch_id, manager_branch)
        )
        return render_template(
            "dashboard.html",
            dashboard=dashboard,
            daily_sales=daily_sales,
            monthly_sales=monthly_sales,
            top_products=top_products,
            category_sales=category_sales,
            category_chart=category_chart,
            low_stock=low_stock,
            recent_activity=activity,
            can_view_audit=role == "admin",
            can_view_inventory=role in {"admin", "manager"},
            branch_options=branch_options,
            selected_branch_id=branch_id,
            filter_start_date=start_value,
            filter_end_date=end_value,
            filter_is_employee=(role == "employee"),
        )

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            identifier = request.form.get("identifier", "").strip()
            password = request.form.get("password", "")
            valid_identifier = 0 < len(identifier) <= STAFF_IDENTIFIER_MAX_LENGTH
            valid_password = 0 < len(password) <= STAFF_PASSWORD_MAX_LENGTH
            normalized_identifier = identifier.lower() if valid_identifier else ""

            if staff_auth_rate_limited(normalized_identifier):
                log_security_event("authentication_failed", "rate_limited")
                flash("Слишком много попыток входа. Попробуйте позже.", "error")
                return render_template("login.html"), 429, {"Retry-After": str(app.config["STAFF_AUTH_RATE_WINDOW"])}

            user = None
            if valid_identifier and valid_password:
                user = models.User.query.filter(
                    db.func.lower(models.User.username) == normalized_identifier
                ).first()
                if user is None:
                    user = models.User.query.filter(
                        db.func.lower(models.User.email) == normalized_identifier
                    ).first()

            password_matches = valid_password and check_password_hash(
                user.password_hash if user is not None else dummy_auth_password_hash, password,
            )
            if user is None or not password_matches or not user.is_active or not user.session_version:
                log_security_event("authentication_failed", "invalid_credentials")
                flash("Неверные данные для входа.", "error")
                return render_template("login.html")

            session.clear()
            session["user_id"] = user.id
            session["username"] = user.username
            session["role"] = (user.role or "").lower()
            session["staff_session_version"] = user.session_version
            flash("Вход выполнен.", "success")
            return redirect(url_for("home"))

        return render_template("login.html")

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            return render_template("register.html"), 403
        return render_template("register.html")

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        flash("Вы вышли из системы.", "success")
        return redirect(url_for("login"))

    @app.route("/profile", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager", "employee")
    def profile():
        user = models.User.query.get(session.get("user_id"))

        if user is None:
            session.clear()
            flash("Срок действия сеанса истёк. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        if request.method == "POST":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_new_password = request.form.get("confirm_new_password", "")

            if not current_password or not new_password or not confirm_new_password:
                flash("Заполните все поля пароля.", "error")
                return render_template("profile.html", user=user)

            if max(map(len, (current_password, new_password, confirm_new_password))) > STAFF_PASSWORD_MAX_LENGTH:
                flash(f"Пароль не может содержать более {STAFF_PASSWORD_MAX_LENGTH} символов.", "error")
                return render_template("profile.html", user=user)

            if not check_password_hash(user.password_hash, current_password):
                flash("Текущий пароль указан неверно.", "error")
                return render_template("profile.html", user=user)

            if len(new_password) < MIN_PASSWORD_LENGTH:
                flash(f"Новый пароль должен содержать не менее {MIN_PASSWORD_LENGTH} символов.", "error")
                return render_template("profile.html", user=user)

            if new_password != confirm_new_password:
                flash("Новые пароли не совпадают.", "error")
                return render_template("profile.html", user=user)

            user.password_hash = generate_password_hash(new_password)
            db.session.commit()

            session.clear()
            flash("Пароль изменён. Войдите в систему с новым паролем.", "success")
            return redirect(url_for("login"))

        return render_template("profile.html", user=user)

    @app.get("/audit-log")
    @role_required("admin")
    def audit_log():
        return render_template("audit_log.html", **audit_page(request.args))

    @app.route("/users")
    @login_required
    @role_required("admin")
    def users():
        user_list = models.User.query.order_by(models.User.created_at.desc()).all()
        employee_options = (
            db.session.query(models.Employee, models.Branch.name)
            .outerjoin(models.Branch, models.Employee.branch_id == models.Branch.id)
            .order_by(models.Employee.full_name.asc())
            .all()
        )
        employee_user_ids = {
            user.employee_id: user.id
            for user in user_list
            if user.employee_id is not None
        }
        employee_branch_names = {
            employee.id: branch_name
            for employee, branch_name in employee_options
        }
        employees_by_id = {
            row[0].id: row[0]
            for row in employee_options
        }
        return render_template(
            "users.html",
            users=user_list,
            current_user_id=session.get("user_id"),
            employee_options=employee_options,
            employee_user_ids=employee_user_ids,
            employee_branch_names=employee_branch_names,
            employees_by_id=employees_by_id,
        )

    @app.route("/users/<int:user_id>/employee", methods=["POST"])
    @login_required
    @role_required("admin")
    def update_user_employee(user_id):
        target_user = models.User.query.get(user_id)
        if target_user is None:
            flash("Пользователь не найден.", "error")
            return redirect(url_for("users"))

        if (target_user.role or "").lower() != "employee":
            flash("Связать сотрудника можно только с учётной записью сотрудника.", "error")
            return redirect(url_for("users"))

        employee_id_value = request.form.get("employee_id", "").strip()
        employee = None
        if employee_id_value:
            try:
                employee_id = parse_record_id(employee_id_value)
            except ValueError:
                flash("Выберите существующего сотрудника.", "error")
                return redirect(url_for("users"))

            employee = models.Employee.query.filter_by(id=employee_id).first()
            if employee is None:
                flash("Выберите существующего сотрудника.", "error")
                return redirect(url_for("users"))

            already_linked = models.User.query.filter(
                models.User.employee_id == employee.id,
                models.User.id != target_user.id,
            ).first()
            if already_linked is not None:
                flash("Этот сотрудник уже связан с другой учётной записью.", "error")
                return redirect(url_for("users"))

        old_employee = target_user.employee
        employee_id = employee.id if employee is not None else None
        if target_user.employee_id != employee_id:
            audit("user_employee_changed", "user", target_user,
                  branch_id=employee.branch_id if employee else old_employee.branch_id if old_employee else None,
                  before={"employee_id": target_user.employee_id}, after={"employee_id": employee_id})
        target_user.employee_id = employee_id
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Не удалось сохранить связь с сотрудником. Обновите страницу и повторите попытку.", "error")
            return redirect(url_for("users"))

        if employee is None:
            flash("Связь с сотрудником снята.", "success")
        else:
            flash("Учётная запись связана с сотрудником.", "success")
        return redirect(url_for("users"))

    @app.route("/users/<int:user_id>/toggle-active", methods=["POST"])
    @login_required
    @role_required("admin")
    def toggle_user_active(user_id):
        target_user = models.User.query.get(user_id)
        if target_user is None:
            flash("Пользователь не найден.", "error")
            return redirect(url_for("users"))

        if target_user.id == session.get("user_id"):
            flash("Нельзя деактивировать собственную учётную запись администратора.", "error")
            return redirect(url_for("users"))

        before = target_user.is_active
        target_user.is_active = not before
        audit("user_activated" if target_user.is_active else "user_deactivated", "user", target_user,
              branch_id=target_user.employee.branch_id if target_user.employee else None,
              before={"is_active": before}, after={"is_active": target_user.is_active})
        db.session.commit()

        status = "активирована" if target_user.is_active else "деактивирована"
        flash(f"Учётная запись пользователя «{target_user.username}» {status}.", "success")
        return redirect(url_for("users"))

    @app.route("/branches")
    @login_required
    @role_required("admin")
    def branches():
        branch_list = models.Branch.query.order_by(models.Branch.name.asc()).all()
        return render_template("branches.html", branches=branch_list)

    @app.route("/branches/<int:branch_id>")
    @login_required
    @role_required("admin")
    def branch_detail(branch_id):
        branch = models.Branch.query.get(branch_id)
        if branch is None:
            flash("Филиал не найден.", "error")
            return redirect(url_for("branches"))

        employee_count = models.Employee.query.filter_by(branch_id=branch.id).count()
        product_count = models.Product.query.filter_by(branch_id=branch.id).count()
        sales_count = models.Sale.query.filter_by(branch_id=branch.id).count()
        return render_template(
            "branch_detail.html",
            branch=branch,
            employee_count=employee_count,
            product_count=product_count,
            sales_count=sales_count,
        )

    @app.route("/branches/create", methods=["GET", "POST"])
    @login_required
    @role_required("admin")
    def branch_create():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            address = request.form.get("address", "").strip()
            phone = request.form.get("phone", "").strip()
            status = request.form.get("status", "").strip().lower()

            if not name:
                flash("Укажите название филиала.", "error")
                return render_template("branch_form.html", branch=None, mode="create", form_action=url_for("branch_create"))

            if not address:
                flash("Укажите адрес филиала.", "error")
                return render_template("branch_form.html", branch=None, mode="create", form_action=url_for("branch_create"))

            if status not in {"active", "inactive"}:
                flash("Выберите корректный статус филиала.", "error")
                return render_template("branch_form.html", branch=None, mode="create", form_action=url_for("branch_create"))

            branch = models.Branch(name=name, address=address, phone=phone or None, status=status)
            db.session.add(branch)
            db.session.flush()
            audit("branch_created", "branch", branch, branch_id=branch.id, after=audit_values(branch, "status"))
            db.session.commit()
            flash("Филиал создан.", "success")
            return redirect(url_for("branches"))

        return render_template("branch_form.html", branch=None, mode="create", form_action=url_for("branch_create"))

    @app.route("/branches/<int:branch_id>/edit", methods=["GET", "POST"])
    @login_required
    @role_required("admin")
    def branch_edit(branch_id):
        branch = models.Branch.query.get(branch_id)
        if branch is None:
            flash("Филиал не найден.", "error")
            return redirect(url_for("branches"))

        if request.method == "POST":
            before = audit_values(branch, "status")
            branch.name = request.form.get("name", "").strip()
            branch.address = request.form.get("address", "").strip()
            branch.phone = request.form.get("phone", "").strip() or None
            branch.status = request.form.get("status", "").strip().lower()

            if not branch.name:
                flash("Укажите название филиала.", "error")
                return render_template("branch_form.html", branch=branch, mode="edit", form_action=url_for("branch_edit", branch_id=branch.id))

            if not branch.address:
                flash("Укажите адрес филиала.", "error")
                return render_template("branch_form.html", branch=branch, mode="edit", form_action=url_for("branch_edit", branch_id=branch.id))

            if branch.status not in {"active", "inactive"}:
                flash("Выберите корректный статус филиала.", "error")
                return render_template("branch_form.html", branch=branch, mode="edit", form_action=url_for("branch_edit", branch_id=branch.id))

            if db.session.is_modified(branch):
                audit("branch_updated", "branch", branch, branch_id=branch.id,
                      before=before, after=audit_values(branch, "status"))
            db.session.commit()
            flash("Данные филиала обновлены.", "success")
            return redirect(url_for("branches"))

        return render_template("branch_form.html", branch=branch, mode="edit", form_action=url_for("branch_edit", branch_id=branch.id))

    @app.route("/branches/<int:branch_id>/delete", methods=["POST"])
    @login_required
    @role_required("admin")
    def branch_delete(branch_id):
        if db.engine.dialect.name == "sqlite":
            db.session.execute(text("BEGIN IMMEDIATE"))
        branch = models.Branch.query.get(branch_id)
        if branch is None:
            flash("Филиал не найден.", "error")
            return redirect(url_for("branches"))

        dependent_checks = [
            (models.Employee.query.filter_by(branch_id=branch.id).first(), "employees"),
            (models.Product.query.filter_by(branch_id=branch.id).first(), "products"),
            (models.BranchInventory.query.filter_by(branch_id=branch.id).first(), "branch_inventory"),
            (models.Sale.query.filter_by(branch_id=branch.id).first(), "sales"),
            (models.Expense.query.filter_by(branch_id=branch.id).first(), "expenses"),
        ]

        if any(record is not None for record, _ in dependent_checks):
            flash("Нельзя удалить филиал: с ним связаны рабочие данные системы.", "error")
            return redirect(url_for("branches"))

        db.session.delete(branch)
        db.session.commit()
        flash("Филиал удалён.", "success")
        return redirect(url_for("branches"))

    @app.route("/employees")
    @login_required
    @role_required("admin", "manager")
    def employees():
        query = models.Employee.query

        search_term = request.args.get("q", "").strip()
        branch_filter = request.args.get("branch_id", "").strip()
        status_filter = request.args.get("status", "").strip().lower()
        sort_option = request.args.get("sort", "hire_newest").strip().lower()

        if search_term:
            pattern = f"%{search_term}%"
            query = query.filter(
                or_(
                    models.Employee.full_name.ilike(pattern),
                    models.Employee.position.ilike(pattern),
                    models.Employee.email.ilike(pattern),
                    models.Employee.phone.ilike(pattern),
                )
            )

        if branch_filter:
            try:
                branch_id = parse_record_id(branch_filter)
            except ValueError:
                branch_id = None
            if branch_id is not None and models.Branch.query.get(branch_id) is not None:
                query = query.filter(models.Employee.branch_id == branch_id)

        if status_filter in {"active", "inactive"}:
            query = query.filter(models.Employee.status == status_filter)

        sort_map = {
            "name_asc": models.Employee.full_name.asc(),
            "name_desc": models.Employee.full_name.desc(),
            "hire_newest": models.Employee.hire_date.desc(),
            "hire_oldest": models.Employee.hire_date.asc(),
        }
        selected_sort = sort_map.get(sort_option, models.Employee.hire_date.desc())
        employee_rows = []
        for employee in query.order_by(selected_sort).all():
            branch = models.Branch.query.get(employee.branch_id)
            employee_rows.append({
                "employee": employee,
                "branch_name": branch.name if branch else "Неизвестный филиал",
            })

        branch_options = models.Branch.query.order_by(models.Branch.name.asc()).all()
        return render_template(
            "employees.html",
            employees=employee_rows,
            branches=branch_options,
            search_query=search_term,
            active_branch=branch_filter,
            active_status=status_filter,
            active_sort=sort_option,
        )

    @app.route("/employees/create", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def employee_create():
        branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        if not branches:
            flash("Перед добавлением сотрудников необходимо создать филиал.", "error")
            return redirect(url_for("branches"))

        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            position = request.form.get("position", "").strip()
            phone = request.form.get("phone", "").strip()
            email = request.form.get("email", "").strip()
            hire_date_raw = request.form.get("hire_date", "").strip()
            branch_id_raw = request.form.get("branch_id", "").strip()
            status = request.form.get("status", "").strip().lower()

            form_data = {
                "full_name": full_name,
                "position": position,
                "phone": phone,
                "email": email,
                "hire_date": hire_date_raw,
                "branch_id": branch_id_raw,
                "status": status,
            }

            if not full_name:
                flash("Укажите ФИО сотрудника.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            if not position:
                flash("Укажите должность сотрудника.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            if not hire_date_raw:
                flash("Укажите дату приёма на работу.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            try:
                parsed_hire_date = datetime.strptime(hire_date_raw, "%Y-%m-%d").date()
            except ValueError:
                flash("Укажите корректную дату приёма в формате ГГГГ-ММ-ДД.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            if not branch_id_raw:
                flash("Выберите филиал.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            try:
                branch_id = parse_record_id(branch_id_raw)
            except ValueError:
                flash("Выберите корректный филиал.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            branch = models.Branch.query.get(branch_id)
            if branch is None:
                flash("Выбранный филиал не существует.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            if status not in {"active", "inactive"}:
                flash("Выберите корректный статус сотрудника.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            if email:
                existing_email = models.Employee.query.filter(
                    db.func.lower(models.Employee.email) == email.lower()
                ).first()
                if existing_email is not None:
                    flash("Сотрудник с такой электронной почтой уже существует.", "error")
                    return render_template("employee_form.html", employee=form_data, branches=branches, mode="create")

            employee = models.Employee(
                full_name=full_name,
                position=position,
                phone=phone or None,
                email=email or None,
                hire_date=parsed_hire_date,
                branch_id=branch.id,
                status=status,
            )
            db.session.add(employee)
            db.session.flush()
            audit("employee_created", "employee", employee, branch_id=employee.branch_id,
                  after=audit_values(employee, "branch_id", "status"))
            db.session.commit()
            flash("Сотрудник добавлен.", "success")
            return redirect(url_for("employees"))

        return render_template("employee_form.html", employee=None, branches=branches, mode="create")

    @app.route("/employees/<int:employee_id>/edit", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def employee_edit(employee_id):
        employee = models.Employee.query.get(employee_id)
        if employee is None:
            flash("Сотрудник не найден.", "error")
            return redirect(url_for("employees"))

        branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        if not branches:
            flash("Перед редактированием сотрудников необходимо создать филиал.", "error")
            return redirect(url_for("branches"))

        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            position = request.form.get("position", "").strip()
            phone = request.form.get("phone", "").strip()
            email = request.form.get("email", "").strip()
            hire_date_raw = request.form.get("hire_date", "").strip()
            branch_id_raw = request.form.get("branch_id", "").strip()
            status = request.form.get("status", "").strip().lower()

            form_data = {
                "full_name": full_name,
                "position": position,
                "phone": phone,
                "email": email,
                "hire_date": hire_date_raw,
                "branch_id": branch_id_raw,
                "status": status,
            }

            if not full_name:
                flash("Укажите ФИО сотрудника.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            if not position:
                flash("Укажите должность сотрудника.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            if not hire_date_raw:
                flash("Укажите дату приёма на работу.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            try:
                parsed_hire_date = datetime.strptime(hire_date_raw, "%Y-%m-%d").date()
            except ValueError:
                flash("Укажите корректную дату приёма в формате ГГГГ-ММ-ДД.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            if not branch_id_raw:
                flash("Выберите филиал.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            try:
                branch_id = parse_record_id(branch_id_raw)
            except ValueError:
                flash("Выберите корректный филиал.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            branch = models.Branch.query.get(branch_id)
            if branch is None:
                flash("Выбранный филиал не существует.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            if status not in {"active", "inactive"}:
                flash("Выберите корректный статус сотрудника.", "error")
                return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            if email:
                duplicate_email = models.Employee.query.filter(
                    db.func.lower(models.Employee.email) == email.lower(),
                    models.Employee.id != employee.id,
                ).first()
                if duplicate_email is not None:
                    flash("Сотрудник с такой электронной почтой уже существует.", "error")
                    return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

            old_branch_id = employee.branch_id
            employee.full_name = full_name
            employee.position = position
            employee.phone = phone or None
            employee.email = email or None
            employee.hire_date = parsed_hire_date
            employee.branch_id = branch.id
            employee.status = status
            if old_branch_id != branch.id:
                audit("employee_branch_changed", "employee", employee, branch_id=branch.id,
                      before={"branch_id": old_branch_id}, after={"branch_id": branch.id})
            db.session.commit()
            flash("Данные сотрудника обновлены.", "success")
            return redirect(url_for("employees"))

        form_data = {
            "full_name": employee.full_name,
            "position": employee.position,
            "phone": employee.phone or "",
            "email": employee.email or "",
            "hire_date": employee.hire_date.isoformat() if employee.hire_date else "",
            "branch_id": str(employee.branch_id),
            "status": employee.status,
        }
        return render_template("employee_form.html", employee=form_data, branches=branches, mode="edit", employee_id=employee.id)

    @app.route("/employees/<int:employee_id>")
    @login_required
    @role_required("admin", "manager")
    def employee_detail(employee_id):
        employee = models.Employee.query.get(employee_id)
        if employee is None:
            flash("Сотрудник не найден.", "error")
            return redirect(url_for("employees"))

        branch = models.Branch.query.get(employee.branch_id)
        return render_template("employee_detail.html", employee=employee, branch=branch)

    @app.route("/employees/<int:employee_id>/delete", methods=["POST"])
    @login_required
    @role_required("admin", "manager")
    def employee_delete(employee_id):
        employee = models.Employee.query.get(employee_id)
        if employee is None:
            flash("Сотрудник не найден.", "error")
            return redirect(url_for("employees"))

        if models.Shift.query.filter_by(employee_id=employee.id).first() is not None:
            flash("Нельзя удалить сотрудника: с ним связаны записи о сменах.", "error")
            return redirect(url_for("employees"))

        db.session.delete(employee)
        db.session.commit()
        flash("Сотрудник удалён.", "success")
        return redirect(url_for("employees"))

    @app.route("/shifts")
    @login_required
    @role_required("admin", "manager")
    def shifts():
        return render_template(
            "placeholder.html",
            page_title="Смены",
            message="Управление сменами отложено. Расписания сотрудников пока недоступны."
        )

    @app.route("/products")
    @login_required
    @role_required("admin", "manager", "employee")
    def products():
        search_query = request.args.get("q", "").strip()
        category_filter = request.args.get("category_id", "").strip()
        active_sort = request.args.get("sort", "name_asc")
        role = (session.get("role") or "").lower()
        branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        branch_error = False

        if role in {"admin", "manager"}:
            selected_branch, branch_error = resolve_management_branch(
                request.args.get("branch_id")
            )
        else:
            user = db.session.get(models.User, session.get("user_id"))
            employee_branch_id = (
                models.resolve_employee_branch_id(user) if user is not None else None
            )
            selected_branch = (
                db.session.get(models.Branch, employee_branch_id)
                if employee_branch_id is not None
                else None
            )
            if selected_branch is None:
                return render_template("403.html", requested_path=request.path), 403
            branches = [selected_branch]

        if branch_error:
            flash("Выбранный филиал не найден. Показан безопасный филиал.", "error")

        branch_filter = (
            str(selected_branch.id) if selected_branch is not None else ""
        )
        query = db.session.query(
            models.Product,
            models.Category.name,
            models.BranchInventory,
        ).join(
            models.Category, models.Product.category_id == models.Category.id
        ).outerjoin(
            models.BranchInventory,
            and_(
                models.BranchInventory.product_id == models.Product.id,
                models.BranchInventory.branch_id == (
                    selected_branch.id if selected_branch is not None else -1
                ),
            ),
        )

        if search_query:
            query = query.filter(
                or_(
                    models.Product.name.ilike(f"%{search_query}%"),
                    models.Product.sku.ilike(f"%{search_query}%"),
                )
            )

        if category_filter:
            try:
                category_filter_id = parse_record_id(category_filter)
            except ValueError:
                category_filter_id = -1
            query = query.filter(models.Product.category_id == category_filter_id)

        sort_columns = {
            "name_asc": models.Product.name.asc(),
            "name_desc": models.Product.name.desc(),
            "price_low": models.Product.selling_price.asc(),
            "price_high": models.Product.selling_price.desc(),
            "stock_low": db.func.coalesce(
                models.BranchInventory.stock_quantity, -1
            ).asc(),
            "stock_high": db.func.coalesce(
                models.BranchInventory.stock_quantity, -1
            ).desc(),
        }
        if active_sort not in sort_columns:
            active_sort = "name_asc"
        product_rows = query.order_by(sort_columns[active_sort]).all()

        return render_template(
            "products.html",
            product_rows=product_rows,
            search_query=search_query,
            category_filter=category_filter,
            branch_filter=branch_filter,
            selected_branch=selected_branch,
            branches=branches,
            active_sort=active_sort,
        )

    @app.route("/products/<int:product_id>")
    @login_required
    @role_required("admin", "manager", "employee")
    def product_detail(product_id):
        product = models.Product.query.filter_by(id=product_id).first()
        if product is None:
            flash("Товар не найден.", "error")
            return redirect(url_for("products"))

        category = models.Category.query.filter_by(id=product.category_id).first()
        role = (session.get("role") or "").lower()
        if role in {"admin", "manager"}:
            branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        else:
            user = db.session.get(models.User, session.get("user_id"))
            employee_branch_id = (
                models.resolve_employee_branch_id(user) if user is not None else None
            )
            employee_branch = (
                db.session.get(models.Branch, employee_branch_id)
                if employee_branch_id is not None
                else None
            )
            if employee_branch is None:
                return render_template("403.html", requested_path=request.path), 403
            branches = [employee_branch]

        inventory_by_branch = {
            inventory.branch_id: inventory
            for inventory in models.BranchInventory.query.filter(
                models.BranchInventory.product_id == product.id,
                models.BranchInventory.branch_id.in_(
                    [branch.id for branch in branches]
                ),
            ).all()
        } if branches else {}
        branch_inventory_rows = [
            (branch, inventory_by_branch.get(branch.id)) for branch in branches
        ]
        return render_template(
            "product_detail.html",
            product=product,
            category=category,
            branch_inventory_rows=branch_inventory_rows,
        )

    @app.route("/products/create", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def product_create():
        form_data = {
            "name": "",
            "sku": "",
            "category_id": "",
            "branch_id": "",
            "purchase_price": "",
            "selling_price": "",
            "stock_quantity": "0",
            "minimum_stock": "0",
        }
        default_branch, _ = resolve_management_branch()
        if default_branch is not None:
            form_data["branch_id"] = str(default_branch.id)

        if request.method == "POST":
            for field in (
                "name",
                "sku",
                "category_id",
                "branch_id",
                "purchase_price",
                "selling_price",
                "stock_quantity",
                "minimum_stock",
            ):
                form_data[field] = request.form.get(field, "").strip()

            product_data = validate_product_form(form_data)
            if product_data is not None:
                product = models.Product(**product_data)
                try:
                    db.session.add(product)
                    db.session.flush()
                    branch_inventory = models.BranchInventory(
                        branch_id=product_data["branch_id"],
                        product_id=product.id,
                        stock_quantity=product_data["stock_quantity"],
                        minimum_stock=product_data["minimum_stock"],
                    )
                    db.session.add(branch_inventory)
                    db.session.flush()
                    sync_low_stock_notifications(branch_inventory)
                    db.session.refresh(product, ["purchase_price", "selling_price"])
                    audit("product_created", "product", product, branch_id=product.branch_id,
                          after=audit_values(product, "category_id", "purchase_price", "selling_price",
                                             "stock_quantity", "minimum_stock"))
                    db.session.commit()
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception("Failed to create product.")
                    flash(
                        "Не удалось создать товар. Попробуйте ещё раз.",
                        "error",
                    )
                    return render_template(
                        "product_form.html",
                        form_data=form_data,
                        mode="create",
                        **product_form_options(),
                    )
                flash("Товар создан.", "success")
                return redirect(url_for("products"))

        return render_template(
            "product_form.html",
            form_data=form_data,
            mode="create",
            **product_form_options(),
        )

    @app.route("/products/<int:product_id>/edit", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def product_edit(product_id):
        product = models.Product.query.filter_by(id=product_id).first()
        if product is None:
            flash("Товар не найден.", "error")
            return redirect(url_for("products"))

        form_data = {
            "name": product.name,
            "sku": product.sku,
            "category_id": str(product.category_id),
            "branch_id": str(product.branch_id),
            "purchase_price": str(product.purchase_price),
            "selling_price": str(product.selling_price),
            "stock_quantity": str(product.stock_quantity),
            "minimum_stock": str(product.minimum_stock),
        }

        if request.method == "POST":
            for field in form_data:
                if field in {"stock_quantity", "minimum_stock"}:
                    continue
                form_data[field] = request.form.get(field, "").strip()

            product_data = validate_product_form(form_data, product.id)
            if product_data is not None:
                fields = ("branch_id", "category_id", "purchase_price", "selling_price")
                before = audit_values(product, *fields)
                for field, value in product_data.items():
                    if field not in {"stock_quantity", "minimum_stock"}:
                        setattr(product, field, value)
                try:
                    if db.session.is_modified(product):
                        db.session.flush()
                        db.session.refresh(product, ["purchase_price", "selling_price"])
                        audit("product_updated", "product", product, branch_id=product.branch_id,
                              before=before, after=audit_values(product, *fields))
                    db.session.commit()
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Failed to update product %s.",
                        product.id,
                    )
                    flash(
                        "Не удалось обновить товар. Попробуйте ещё раз.",
                        "error",
                    )
                    return render_template(
                        "product_form.html",
                        form_data=form_data,
                        product_id=product.id,
                        mode="edit",
                        **product_form_options(),
                    )
                flash("Данные товара обновлены.", "success")
                return redirect(url_for("product_detail", product_id=product.id))

        return render_template(
            "product_form.html",
            form_data=form_data,
            product_id=product.id,
            mode="edit",
            **product_form_options(),
        )

    @app.route("/products/<int:product_id>/delete", methods=["POST"])
    @login_required
    @role_required("admin", "manager")
    def product_delete(product_id):
        if db.engine.dialect.name == "sqlite":
            db.session.execute(text("BEGIN IMMEDIATE"))
        product = models.Product.query.filter_by(id=product_id).first()
        if product is None:
            flash("Товар не найден.", "error")
            return redirect(url_for("products"))

        if models.SaleItem.query.filter_by(product_id=product.id).first() is not None:
            flash("Нельзя удалить товар: он указан в истории продаж.", "error")
            return redirect(url_for("product_detail", product_id=product.id))

        if models.InventoryTransaction.query.filter_by(product_id=product.id).first() is not None:
            flash("Нельзя удалить товар: для него сохранена история складских операций.", "error")
            return redirect(url_for("product_detail", product_id=product.id))

        audit("product_deleted", "product", product, branch_id=product.branch_id,
              before=audit_values(product, "category_id", "purchase_price", "selling_price"))
        for inventory in product.branch_inventories:
            resolve_low_stock_notifications(inventory)
            db.session.delete(inventory)
        db.session.delete(product)
        db.session.commit()
        flash("Товар удалён.", "success")
        return redirect(url_for("products"))

    @app.route("/categories")
    @login_required
    @role_required("admin", "manager")
    def categories():
        category_list = models.Category.query.order_by(models.Category.name.asc()).all()
        return render_template("categories.html", categories=category_list)

    @app.route("/categories/create", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def category_create():
        if request.method == "POST":
            name = request.form.get("name", "").strip()

            if not name:
                flash("Укажите название категории.", "error")
                return render_template(
                    "category_form.html",
                    category=None,
                    category_name=name,
                    mode="create",
                )

            duplicate = models.Category.query.filter(
                db.func.lower(models.Category.name) == name.lower()
            ).first()
            if duplicate is not None:
                flash("Категория с таким названием уже существует.", "error")
                return render_template(
                    "category_form.html",
                    category=None,
                    category_name=name,
                    mode="create",
                )

            category = models.Category(name=name)
            db.session.add(category)
            db.session.commit()
            flash("Категория создана.", "success")
            return redirect(url_for("categories"))

        return render_template(
            "category_form.html",
            category=None,
            category_name="",
            mode="create",
        )

    @app.route("/categories/<int:category_id>/edit", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def category_edit(category_id):
        category = models.Category.query.get(category_id)
        if category is None:
            flash("Категория не найдена.", "error")
            return redirect(url_for("categories"))

        if request.method == "POST":
            name = request.form.get("name", "").strip()

            if not name:
                flash("Укажите название категории.", "error")
                return render_template(
                    "category_form.html",
                    category=category,
                    category_name=name,
                    mode="edit",
                )

            duplicate = models.Category.query.filter(
                db.func.lower(models.Category.name) == name.lower(),
                models.Category.id != category.id,
            ).first()
            if duplicate is not None:
                flash("Категория с таким названием уже существует.", "error")
                return render_template(
                    "category_form.html",
                    category=category,
                    category_name=name,
                    mode="edit",
                )

            category.name = name
            db.session.commit()
            flash("Данные категории обновлены.", "success")
            return redirect(url_for("categories"))

        return render_template(
            "category_form.html",
            category=category,
            category_name=category.name,
            mode="edit",
        )

    @app.route("/categories/<int:category_id>/delete", methods=["POST"])
    @login_required
    @role_required("admin", "manager")
    def category_delete(category_id):
        category = models.Category.query.get(category_id)
        if category is None:
            flash("Категория не найдена.", "error")
            return redirect(url_for("categories"))

        if models.Product.query.filter_by(category_id=category.id).first() is not None:
            flash("Нельзя удалить категорию: она используется в карточках товаров.", "error")
            return redirect(url_for("categories"))

        db.session.delete(category)
        db.session.commit()
        flash("Категория удалена.", "success")
        return redirect(url_for("categories"))

    @app.route("/inventory", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def inventory():
        branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        if not branches:
            flash("Перед управлением складом необходимо создать филиал.", "error")
            return render_template(
                "inventory.html",
                branches=[],
                selected_branch=None,
                branch_inventory_rows=[],
                available_products=[],
                transaction_rows=[],
            )

        branch_id_value = (
            request.form.get("branch_id")
            if request.method == "POST"
            else request.args.get("branch_id")
        )
        selected_branch, invalid_branch_request = resolve_management_branch(
            branch_id_value
        )
        if invalid_branch_request:
            flash("Выберите существующий филиал.", "error")
            if request.method == "POST":
                if selected_branch is not None:
                    return redirect(
                        url_for("inventory", branch_id=selected_branch.id)
                    )
                return redirect(url_for("inventory"))
        if selected_branch is None:
            return render_template(
                "inventory.html",
                branches=[],
                selected_branch=None,
                branch_inventory_rows=[],
                available_products=[],
                transaction_rows=[],
            )
        selected_branch_id = selected_branch.id

        def inventory_redirect():
            return redirect(
                url_for("inventory", branch_id=selected_branch_id)
            )

        def positive_or_zero_integer(field_name, label):
            value = request.form.get(field_name, "").strip()
            try:
                parsed = int(value)
                if not 0 <= parsed <= MAX_STOCK_QUANTITY:
                    raise ValueError
                return parsed
            except ValueError:
                flash(f"Поле «{label}» должно содержать целое число от 0 до {MAX_STOCK_QUANTITY}.", "error")
                return None

        if request.method == "POST":
            action = request.form.get("action", "").strip()

            if action == "sync_low_stock":
                try:
                    if db.engine.dialect.name == "sqlite":
                        db.session.execute(text("BEGIN IMMEDIATE"))
                    for branch_inventory in models.BranchInventory.query.all():
                        sync_low_stock_notifications(branch_inventory)
                    db.session.commit()
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception("Failed to synchronize branch low-stock notifications.")
                    flash("Не удалось обновить уведомления о низком остатке. Попробуйте ещё раз.", "error")
                else:
                    flash("Уведомления об остатках обновлены.", "success")
                return inventory_redirect()

            product_id_value = request.form.get("product_id", "").strip()
            try:
                product_id = parse_record_id(product_id_value)
            except ValueError:
                flash("Выберите существующий товар.", "error")
                return inventory_redirect()

            product = models.Product.query.filter_by(id=product_id).first()
            if product is None:
                flash("Выбранный товар не существует.", "error")
                return inventory_redirect()

            if action == "assign":
                initial_stock = positive_or_zero_integer(
                    "initial_stock",
                    "Начальный остаток",
                )
                minimum_stock = positive_or_zero_integer(
                    "minimum_stock",
                    "Минимальный остаток",
                )
                if initial_stock is None or minimum_stock is None:
                    return inventory_redirect()

                existing_assignment = models.BranchInventory.query.filter_by(
                    branch_id=selected_branch_id,
                    product_id=product.id,
                ).first()
                if existing_assignment is not None:
                    flash(
                        "Этот товар уже добавлен в выбранный филиал.",
                        "error",
                    )
                    return inventory_redirect()

                branch_inventory = models.BranchInventory(
                    branch_id=selected_branch_id,
                    product_id=product.id,
                    stock_quantity=initial_stock,
                    minimum_stock=minimum_stock,
                )
                try:
                    db.session.add(branch_inventory)
                    db.session.flush()
                    if initial_stock > 0:
                        db.session.add(
                            models.InventoryTransaction(
                                product_id=product.id,
                                branch_inventory_id=branch_inventory.id,
                                transaction_type="stock_in",
                                quantity=initial_stock,
                            )
                        )
                    sync_low_stock_notifications(branch_inventory)
                    audit("inventory_assigned", "inventory", branch_inventory, branch_id=selected_branch_id,
                          after=audit_values(branch_inventory, "product_id", "stock_quantity", "minimum_stock"))
                    db.session.commit()
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Failed to assign product %s to branch %s.",
                        product.id,
                        selected_branch_id,
                    )
                    flash(
                        "Не удалось добавить товар. Возможно, он уже есть в этом филиале.",
                        "error",
                    )
                    return inventory_redirect()

                flash("Товар успешно добавлен в филиал.", "success")
                return inventory_redirect()

            branch_inventory = models.BranchInventory.query.filter_by(
                branch_id=selected_branch_id,
                product_id=product.id,
            ).first()
            if branch_inventory is None:
                flash(
                    "Выбранный товар не добавлен в этот филиал.",
                    "error",
                )
                return inventory_redirect()

            if action == "threshold":
                minimum_stock = positive_or_zero_integer(
                    "minimum_stock",
                    "Минимальный остаток",
                )
                if minimum_stock is None:
                    return inventory_redirect()
                try:
                    if db.engine.dialect.name == "sqlite":
                        db.session.execute(text("BEGIN IMMEDIATE"))
                    # Checkout may have committed after the first inventory lookup.
                    db.session.refresh(branch_inventory, with_for_update=db.engine.dialect.name != "sqlite")
                    old_minimum = branch_inventory.minimum_stock
                    branch_inventory.minimum_stock = minimum_stock
                    sync_low_stock_notifications(branch_inventory)
                    if old_minimum != minimum_stock:
                        audit("inventory_threshold_changed", "inventory", branch_inventory, branch_id=selected_branch_id,
                              before={"minimum_stock": old_minimum},
                              after={"product_id": product.id, "minimum_stock": minimum_stock})
                    db.session.commit()
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Failed to update minimum stock for branch inventory %s.",
                        branch_inventory.id,
                    )
                    flash(
                        "Не удалось обновить минимальный остаток.",
                        "error",
                    )
                    return inventory_redirect()
                flash("Минимальный остаток обновлён.", "success")
                return inventory_redirect()

            transaction_type = request.form.get(
                "transaction_type",
                "",
            ).strip()
            if action != "movement" or transaction_type not in {
                "stock_in",
                "write_off",
            }:
                flash("Выберите корректную складскую операцию.", "error")
                return inventory_redirect()

            quantity_value = request.form.get("quantity", "").strip()
            try:
                quantity = int(quantity_value)
                if not 1 <= quantity <= MAX_STOCK_QUANTITY:
                    raise ValueError
            except ValueError:
                flash(f"Количество должно быть целым числом от 1 до {MAX_STOCK_QUANTITY}.", "error")
                return inventory_redirect()

            stock_update = update(models.BranchInventory).where(
                models.BranchInventory.id == branch_inventory.id,
                models.BranchInventory.branch_id == selected_branch_id,
                models.BranchInventory.product_id == product.id,
            )
            if transaction_type == "stock_in":
                stock_update = stock_update.where(
                    models.BranchInventory.stock_quantity <= MAX_STOCK_QUANTITY - quantity
                ).values(
                    stock_quantity=(
                        models.BranchInventory.stock_quantity + quantity
                    )
                )
            else:
                stock_update = stock_update.where(
                    models.BranchInventory.stock_quantity >= quantity
                ).values(
                    stock_quantity=(
                        models.BranchInventory.stock_quantity - quantity
                    )
                )

            try:
                result = db.session.execute(stock_update)
                if result.rowcount != 1:
                    db.session.rollback()
                    if transaction_type == "stock_in":
                        flash(f"Остаток не может превышать {MAX_STOCK_QUANTITY}. Обновите страницу и попробуйте ещё раз.", "error")
                    else:
                        flash("Недостаточно товара на складе для списания. Обновите страницу и попробуйте ещё раз.", "error")
                    return inventory_redirect()

                db.session.refresh(branch_inventory)
                db.session.add(
                    models.InventoryTransaction(
                        product_id=product.id,
                        branch_inventory_id=branch_inventory.id,
                        transaction_type=transaction_type,
                        quantity=quantity,
                    )
                )
                sync_low_stock_notifications(branch_inventory)
                stock_after = branch_inventory.stock_quantity
                stock_before = stock_after - quantity if transaction_type == "stock_in" else stock_after + quantity
                audit(f"inventory_{transaction_type}", "inventory", branch_inventory, branch_id=selected_branch_id,
                      before={"stock_quantity": stock_before},
                      after={"product_id": product.id, "stock_quantity": stock_after, "quantity": quantity})
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                current_app.logger.exception(
                    "Failed to record inventory movement for branch inventory %s.",
                    branch_inventory.id,
                )
                flash(
                    "Не удалось сохранить складскую операцию. "
                    "Остаток не изменён.",
                    "error",
                )
                return inventory_redirect()

            flash("Операция с остатком успешно выполнена.", "success")
            return inventory_redirect()

        branch_inventory_rows = models.BranchInventory.query.join(
            models.Product,
            models.BranchInventory.product_id == models.Product.id,
        ).filter(
            models.BranchInventory.branch_id == selected_branch_id
        ).order_by(
            models.Product.name.asc(),
            models.Product.id.asc(),
        ).all()
        assigned_product_ids = db.session.query(
            models.BranchInventory.product_id
        ).filter(
            models.BranchInventory.branch_id == selected_branch_id
        )
        available_products = models.Product.query.filter(
            ~models.Product.id.in_(assigned_product_ids)
        ).order_by(
            models.Product.name.asc(),
            models.Product.id.asc(),
        ).all()

        transaction_rows = db.session.query(
            models.InventoryTransaction,
            models.Product.name,
            models.Product.sku,
            db.func.coalesce(
                models.Branch.name,
                selected_branch.name,
            ),
        ).outerjoin(
            models.BranchInventory,
            models.InventoryTransaction.branch_inventory_id
            == models.BranchInventory.id,
        ).join(
            models.Product,
            models.Product.id
            == db.func.coalesce(
                models.BranchInventory.product_id,
                models.InventoryTransaction.product_id,
            ),
        ).outerjoin(
            models.Branch,
            models.BranchInventory.branch_id == models.Branch.id,
        ).filter(
            or_(
                models.BranchInventory.branch_id == selected_branch_id,
                (
                    models.InventoryTransaction.branch_inventory_id.is_(None)
                    & (models.Product.branch_id == selected_branch_id)
                ),
            )
        ).order_by(
            models.InventoryTransaction.created_at.desc(),
            models.InventoryTransaction.id.desc(),
        ).limit(25).all()

        low_stock_only = request.args.get("low_stock") == "1"
        return render_template(
            "inventory.html",
            branches=branches,
            selected_branch=selected_branch,
            branch_inventory_rows=branch_inventory_rows,
            low_stock_only=low_stock_only,
            stock_rows=[row for row in branch_inventory_rows if row.stock_quantity <= row.minimum_stock]
            if low_stock_only else branch_inventory_rows,
            available_products=available_products,
            transaction_rows=transaction_rows,
        )

    @app.route("/notifications")
    @login_required
    @role_required("admin", "manager", "employee")
    def notifications():
        query = visible_notifications(_current_staff())
        per_page = 25
        pages = max(1, (query.count() + per_page - 1) // per_page)
        page = min(max(1, request.args.get("page", 1, type=int)), pages)
        user_notifications = query.order_by(
            models.Notification.created_at.desc(),
            models.Notification.id.desc(),
        ).offset((page - 1) * per_page).limit(per_page).all()
        return render_template(
            "notifications.html",
            notifications=user_notifications,
            page=page,
            pages=pages,
        )

    @app.route("/notifications/<int:notification_id>/read", methods=["POST"])
    @login_required
    @role_required("admin", "manager", "employee")
    def notification_mark_read(notification_id):
        notification = visible_notifications(_current_staff()).filter_by(id=notification_id).first()
        page = request.form.get("page", 1, type=int)
        if notification is None:
            flash("Уведомление не найдено.", "error")
            return redirect(url_for("notifications", page=page))

        notification.is_read = True
        db.session.commit()
        flash("Уведомление отмечено как прочитанное.", "success")
        return redirect(url_for("notifications", page=page))

    @app.route("/notifications/read-all", methods=["POST"])
    @login_required
    @role_required("admin", "manager", "employee")
    def notifications_mark_all_read():
        visible_notifications(_current_staff()).filter_by(is_read=False).update(
            {"is_read": True}, synchronize_session=False,
        )
        db.session.commit()
        flash("Все уведомления отмечены как прочитанные.", "success")
        return redirect(url_for("notifications", page=request.form.get("page", 1, type=int)))

    @app.route("/sales")
    @login_required
    @role_required("admin", "manager", "employee")
    def sales():
        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        role = (user.role or "").lower()
        if role not in {"admin", "manager", "employee"}:
            return render_template("403.html", requested_path=request.path), 403

        branches = models.Branch.query.order_by(models.Branch.name.asc()).all() if role != "employee" else []
        selected_branch = None
        branch_error = None

        if role == "employee":
            branch_id = models.resolve_employee_branch_id(user)
            if branch_id is None:
                branch_error = (
                    "Для работы с кассой администратор должен связать вашу "
                    "учётную запись с сотрудником, у которого указан действующий филиал."
                )
            else:
                selected_branch = db.session.get(models.Branch, branch_id)
                if selected_branch is None:
                    branch_error = (
                        "Не удалось определить филиал для вашей учётной записи. "
                        "Обратитесь к администратору."
                    )
        elif not branches:
            branch_error = "Для работы с кассой сначала необходимо создать филиал."
        else:
            selected_branch, invalid_branch_request = resolve_management_branch(
                request.args.get("branch_id"), branches=branches,
            )
            if invalid_branch_request:
                flash(
                    "Выбранный филиал не найден. Показан безопасный филиал.",
                    "error",
                )

        branch_inventory_rows = []
        customers = []
        if selected_branch is not None:
            branch_inventory_rows = (
                db.session.query(models.BranchInventory, models.Product)
                .join(
                    models.Product,
                    models.Product.id == models.BranchInventory.product_id,
                )
                .filter(models.BranchInventory.branch_id == selected_branch.id)
                .order_by(models.Product.name.asc(), models.Product.sku.asc())
                .all()
            )
            customers = db.session.query(models.Customer.id, models.Customer.name).order_by(
                models.Customer.name.asc(), models.Customer.id.asc(),
            ).all()

        return render_template(
            "sales.html",
            branches=branches if role in {"admin", "manager"} else [],
            selected_branch=selected_branch,
            checkout_scope=hashlib.sha256(user.session_version.encode("ascii")).hexdigest(),
            branch_inventory_rows=branch_inventory_rows,
            customers=customers,
            branch_error=branch_error,
            can_select_branch=role in {"admin", "manager"},
        )

    @app.route("/sales/loyalty-quote", methods=["POST"])
    @login_required
    @role_required("admin", "manager", "employee")
    def sales_loyalty_quote():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Некорректный запрос расчёта бонусов."), 400
        customer_id = payload.get("customer_id")
        items = payload.get("items")
        if (
            type(customer_id) is not int
            or customer_id < 1
            or not isinstance(items, list)
            or not items
        ):
            return jsonify(error="Выберите клиента и добавьте товары в корзину."), 400
        if len(items) > MAX_CART_ITEMS:
            return jsonify(error=f"В корзине может быть не больше {MAX_CART_ITEMS} позиций."), 400

        user = db.session.get(models.User, session.get("user_id"))
        customer = db.session.get(models.Customer, customer_id)
        if user is None or not user.is_active:
            return jsonify(error="Учётная запись недоступна. Войдите снова."), 401
        if customer is None:
            return jsonify(error="Выбранный клиент не найден."), 400

        role = (user.role or "").lower()
        if role == "employee":
            branch_id = models.resolve_employee_branch_id(user)
        elif role in {"admin", "manager"}:
            branch_id = payload.get("branch_id")
            if type(branch_id) is not int or branch_id < 1:
                branch_id = None
        else:
            return jsonify(error="У вас нет доступа к кассе."), 403
        branch = db.session.get(models.Branch, branch_id) if branch_id else None
        if branch is None:
            return jsonify(error="Выбранный филиал не найден."), 400

        product_quantities = {}
        for item in items:
            if not isinstance(item, dict):
                return jsonify(error="Некорректный состав корзины."), 400
            product_id = item.get("product_id")
            quantity = item.get("quantity")
            if (
                type(product_id) is not int
                or product_id < 1
                or type(quantity) is not int
                or not 1 <= quantity <= MAX_STOCK_QUANTITY
                or product_id in product_quantities
            ):
                return jsonify(error="Некорректный состав корзины."), 400
            product_quantities[product_id] = quantity

        products = {
            product.id: product
            for product in models.Product.query.filter(
                models.Product.id.in_(product_quantities)
            ).all()
        }
        inventory = {
            row.product_id: row
            for row in models.BranchInventory.query.filter(
                models.BranchInventory.branch_id == branch.id,
                models.BranchInventory.product_id.in_(product_quantities),
            ).all()
        }
        if len(products) != len(product_quantities) or len(inventory) != len(product_quantities):
            return jsonify(error="Один из товаров недоступен в выбранном филиале."), 400

        subtotal = Decimal("0.00")
        for product_id, quantity in product_quantities.items():
            product = products[product_id]
            if inventory[product_id].stock_quantity < quantity:
                return jsonify(error=f"Недостаточно товара «{product.name}» на складе."), 400
            if (
                not isinstance(product.selling_price, Decimal)
                or not product.selling_price.is_finite()
                or product.selling_price < 0
            ):
                return jsonify(error=f"Для товара «{product.name}» указана некорректная цена."), 400
            subtotal += product.selling_price * quantity

        balance = (
            db.session.query(
                db.func.coalesce(db.func.sum(models.LoyaltyTransaction.points), 0)
            )
            .filter_by(customer_id=customer.id)
            .scalar()
        )
        return jsonify(
            available_points=int(balance or 0),
            maximum_redemption=calculate_redemption_limit(subtotal, int(balance or 0)),
        )

    @app.route("/sales/history")
    @login_required
    @role_required("admin", "manager", "employee")
    def sales_history():
        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        role = (user.role or "").lower()
        if role not in {"admin", "manager", "employee"}:
            return render_template("403.html", requested_path=request.path), 403

        branches = models.Branch.query.order_by(models.Branch.name.asc()).all() if role != "employee" else []
        selected_branch = None
        if role in {"admin", "manager"}:
            requested_branch = request.args.get("branch_id")
            if requested_branch == "all":
                branch_error = False
            else:
                selected_branch, branch_error = resolve_management_branch(
                    requested_branch, branches=branches,
                )
            if branch_error:
                flash(
                    "Выбранный филиал не найден. Показан безопасный филиал.",
                    "error",
                )
        else:
            employee_branch_id = models.resolve_employee_branch_id(user)
            if employee_branch_id is None:
                return render_template("403.html", requested_path=request.path), 403
            selected_branch = db.session.get(models.Branch, employee_branch_id)
            if selected_branch is None:
                return render_template("403.html", requested_path=request.path), 403
            branches = [selected_branch]

        payment_method = request.args.get("payment_method", "").strip()
        if payment_method not in {"", "cash", "card"}:
            flash("Выбран недопустимый способ оплаты.", "error")
            payment_method = ""

        date_from_value = request.args.get("date_from", "").strip()
        date_to_value = request.args.get("date_to", "").strip()
        try:
            date_from, date_to = parse_reporting_period(date_from_value, date_to_value)
        except ReportingDateError as error:
            flash(f"{error.localized} Показаны записи без фильтра по датам.", "error")
            date_from = date_to = None

        sales_query = models.Sale.query.join(models.Branch, models.Sale.branch_id == models.Branch.id)
        if selected_branch is not None:
            sales_query = sales_query.filter(
                models.Sale.branch_id == selected_branch.id
            )
        if payment_method:
            sales_query = sales_query.filter(
                models.Sale.payment_method == payment_method
            )
        sales_query = sales_query.filter(*sale_date_conditions(models.Sale.created_at, date_from, date_to))

        total_sales = sales_query.with_entities(db.func.count()).scalar()
        per_page = 20
        pages = max(1, (total_sales + per_page - 1) // per_page)
        requested_page = request.args.get("page", default=1, type=int) or 1
        page = min(max(requested_page, 1), pages)
        sale_rows = (
            sales_query.with_entities(models.Sale, models.Branch, models.User, models.Customer)
            .outerjoin(models.User, models.Sale.created_by_user_id == models.User.id)
            .outerjoin(models.Customer, models.Sale.customer_id == models.Customer.id)
            .order_by(
                models.Sale.created_at.desc(),
                models.Sale.id.desc(),
            )
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )

        filter_args = {}
        if role in {"admin", "manager"}:
            filter_args["branch_id"] = (
                str(selected_branch.id) if selected_branch is not None else "all"
            )
        if payment_method:
            filter_args["payment_method"] = payment_method
        if date_from_value:
            filter_args["date_from"] = date_from_value
        if date_to_value:
            filter_args["date_to"] = date_to_value

        return render_template(
            "sales_history.html",
            sales=sale_rows,
            branches=branches if role in {"admin", "manager"} else [],
            selected_branch=selected_branch,
            can_select_branch=role in {"admin", "manager"},
            payment_method=payment_method,
            date_from_value=date_from_value,
            date_to_value=date_to_value,
            filter_args=filter_args,
            page=page,
            pages=pages,
            total_sales=total_sales,
        )

    @app.get("/loyalty/claim")
    def guest_loyalty_claim_landing():
        response = make_response(render_template("loyalty_claim.html"))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post("/loyalty/claim/validate")
    def guest_loyalty_claim_validate():
        if claim_validation_rate_limited():
            response = jsonify(
                status="rate_limited",
                message="Слишком много попыток. Повторите позже.",
            )
            response.status_code = 429
            response.headers["Retry-After"] = str(
                app.config["LOYALTY_CLAIM_RATE_WINDOW"]
            )
            response.headers["Cache-Control"] = "no-store"
            return response

        payload = request.get_json(silent=True)
        token = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
            response = jsonify(
                status="invalid",
                message="Ссылка недействительна или срок её действия истёк.",
            )
            response.status_code = 404
            response.headers["Cache-Control"] = "no-store"
            return response

        token_hash = hash_claim_token(token)
        claim = models.GuestLoyaltyClaim.query.filter_by(
            token_hash=token_hash
        ).first()
        if claim is None or not hmac.compare_digest(claim.token_hash, token_hash):
            response = jsonify(
                status="invalid",
                message="Ссылка недействительна или срок её действия истёк.",
            )
            response.status_code = 404
        elif claim.claimed_at is not None:
            response = jsonify(
                status="claimed",
                message="Эта ссылка уже использована.",
            )
            response.status_code = 409
        elif claim.expires_at <= datetime.now(timezone.utc).replace(tzinfo=None):
            response = jsonify(
                status="expired",
                message="Срок действия ссылки истёк.",
            )
            response.status_code = 410
        else:
            sale = db.session.get(models.Sale, claim.sale_id)
            if (
                sale is None
                or sale.customer_id is not None
                or sale.branch_id != claim.branch_id
                or models.LoyaltyTransaction.query.filter_by(
                    sale_id=claim.sale_id
                ).first() is not None
            ):
                response = jsonify(
                    status="invalid",
                    message="Ссылка недействительна или срок её действия истёк.",
                )
                response.status_code = 404
            elif claim.points <= 0:
                response = jsonify(
                    status="no_points",
                    message="За эту покупку бонусные баллы не начисляются.",
                )
            else:
                response = jsonify(
                    status="available",
                    points=claim.points,
                    message=(
                        f"За покупку можно получить {claim.points} бонусных баллов. "
                        "Для получения баллов потребуется вход или регистрация."
                    ),
                    login_url=url_for("customer_portal_login"),
                    register_url=url_for("customer_portal_register"),
                )
                remaining_seconds = max(
                    1,
                    int((claim.expires_at - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()),
                )
                response.set_cookie(
                    "bms_pending_loyalty_claim",
                    token,
                    max_age=remaining_seconds,
                    secure=urlsplit(resolve_guest_claim_base_url() or "").scheme == "https",
                    httponly=True,
                    samesite="Lax",
                    path="/portal",
                )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.route("/portal/register", methods=["GET", "POST"])
    def customer_portal_register():
        if portal_session_is_current():
            return redirect(url_for("customer_portal_dashboard"))

        if request.method == "POST":
            if not valid_portal_csrf():
                abort(400)
            phone_input = request.form.get("phone", "").strip()
            phone_digits = normalize_customer_phone(phone_input)
            rate_value = phone_digits or hashlib.sha256(
                phone_input[:30].encode("utf-8")
            ).hexdigest()
            if customer_auth_rate_limited("register", rate_value):
                return render_template("customer_portal_register.html"), 429

            name = request.form.get("name", "").strip()
            password = request.form.get("password", "")
            confirmation = request.form.get("confirm_password", "")
            if not name or len(name) > 120:
                flash("Укажите имя длиной не более 120 символов.", "error")
            elif phone_digits is None:
                flash("Укажите корректный номер телефона (от 7 до 15 цифр).", "error")
            elif len(password) < MIN_PASSWORD_LENGTH or len(password) > 128:
                flash(
                    f"Пароль должен содержать от {MIN_PASSWORD_LENGTH} до 128 символов.",
                    "error",
                )
            elif password != confirmation:
                flash("Пароли не совпадают.", "error")
            else:
                try:
                    with db.session.begin():
                        if db.engine.dialect.name == "sqlite":
                            db.session.execute(text("BEGIN IMMEDIATE"))
                        existing_customer = find_customer_by_phone(phone_digits)
                        if existing_customer is not None:
                            raise ValueError(
                                "Этот номер уже есть в базе клиентов. "
                                "Обратитесь к сотруднику магазина для подтверждения и подключения аккаунта."
                            )
                        customer = models.Customer(
                            name=name,
                            phone=f"+{phone_digits}",
                            registration_date=date.today(),
                            password_hash=generate_password_hash(password),
                        )
                        db.session.add(customer)
                        db.session.flush()
                except ValueError as error:
                    db.session.rollback()
                    flash(
                        "Если аккаунт можно создать, регистрация завершена. "
                        "Если номер уже используется, обратитесь в магазин для безопасного подключения.",
                        "success",
                    )
                    return redirect(url_for("customer_portal_login"))
                except IntegrityError:
                    db.session.rollback()
                    flash(
                        "Если аккаунт можно создать, регистрация завершена. "
                        "Если номер уже используется, обратитесь в магазин для безопасного подключения.",
                        "success",
                    )
                    return redirect(url_for("customer_portal_login"))
                else:
                    flash(
                        "Если аккаунт можно создать, регистрация завершена. "
                        "Если номер уже используется, обратитесь в магазин для безопасного подключения.",
                        "success",
                    )
                    return redirect(url_for("customer_portal_login"))

        return render_template("customer_portal_register.html")

    @app.route("/portal/login", methods=["GET", "POST"])
    def customer_portal_login():
        if portal_session_is_current():
            return redirect(url_for("customer_portal_claim"))

        if request.method == "POST":
            if not valid_portal_csrf():
                abort(400)
            phone_input = request.form.get("phone", "").strip()
            phone_digits = normalize_customer_phone(phone_input)
            rate_value = phone_digits or hashlib.sha256(
                phone_input[:30].encode("utf-8")
            ).hexdigest()
            if customer_auth_rate_limited("login", rate_value):
                return render_template("customer_portal_login.html"), 429

            password = request.form.get("password", "")
            customer = (
                find_customer_by_phone(phone_digits)
                if phone_digits is not None and len(password) <= 128
                else None
            )
            password_hash = (
                customer.password_hash
                if customer is not None and customer.password_hash
                else dummy_auth_password_hash
            )
            password_matches = (
                check_password_hash(password_hash, password)
                if len(password) <= 128
                else False
            )
            if (
                customer is None
                or not customer.password_hash
                or not password_matches
            ):
                flash("Неверный номер телефона или пароль.", "error")
            else:
                session.clear()
                session.permanent = True
                session["customer_id"] = customer.id
                session["customer_session_version"] = customer.portal_session_version
                session["portal_csrf_token"] = secrets.token_urlsafe(32)
                return redirect(url_for("customer_portal_claim"))

        return render_template("customer_portal_login.html")

    @app.post("/portal/logout")
    @customer_login_required
    def customer_portal_logout():
        if not valid_portal_csrf():
            abort(400)
        session.clear()
        response = redirect(url_for("customer_portal_login"))
        response.delete_cookie(
            "bms_pending_loyalty_claim",
            path="/portal",
            secure=(urlsplit(request.host_url).scheme == "https"),
            httponly=True,
            samesite="Lax",
        )
        return response

    @app.get("/portal")
    @customer_login_required
    def customer_portal_dashboard():
        customer = current_portal_customer()
        if customer is None:
            clear_portal_session()
            return redirect(url_for("customer_portal_login"))

        transactions = (
            models.LoyaltyTransaction.query.filter_by(customer_id=customer.id)
            .order_by(models.LoyaltyTransaction.created_at.desc(), models.LoyaltyTransaction.id.desc())
            .limit(10)
            .all()
        )
        balance = (
            db.session.query(
                db.func.coalesce(db.func.sum(models.LoyaltyTransaction.points), 0)
            )
            .filter_by(customer_id=customer.id)
            .scalar()
        )
        earned_total = (
            db.session.query(
                db.func.coalesce(db.func.sum(models.LoyaltyTransaction.points), 0)
            )
            .filter_by(customer_id=customer.id, transaction_type="earn")
            .scalar()
        )
        redeemed_total = (
            db.session.query(
                db.func.coalesce(db.func.sum(-models.LoyaltyTransaction.points), 0)
            )
            .filter_by(customer_id=customer.id, transaction_type="redeem")
            .scalar()
        )
        return render_template(
            "customer_portal_dashboard.html",
            customer=customer,
            transactions=transactions,
            balance=balance,
            earned_total=earned_total,
            redeemed_total=redeemed_total,
        )

    @app.route("/portal/claim", methods=["GET", "POST"])
    @customer_login_required
    def customer_portal_claim():
        token = request.cookies.get("bms_pending_loyalty_claim", "")
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
            return redirect(url_for("customer_portal_dashboard"))
        token_hash = hash_claim_token(token)

        if request.method == "GET":
            customer = current_portal_customer()
            if customer is None:
                clear_portal_session()
                return redirect(url_for("customer_portal_login"))
            claim = models.GuestLoyaltyClaim.query.filter_by(
                token_hash=token_hash
            ).first()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if (
                claim is None
                or not hmac.compare_digest(claim.token_hash, token_hash)
                or claim.claimed_at is not None
                or claim.expires_at <= now
                or claim.points <= 0
            ):
                return render_template(
                    "customer_portal_claim.html",
                    claim=None,
                    message="Ссылка недействительна, уже использована или срок её действия истёк.",
                ), 404
            sale = db.session.get(models.Sale, claim.sale_id)
            if (
                sale is None
                or sale.customer_id is not None
                or sale.branch_id != claim.branch_id
                or models.LoyaltyTransaction.query.filter_by(
                    sale_id=claim.sale_id
                ).first() is not None
            ):
                return render_template(
                    "customer_portal_claim.html",
                    claim=None,
                    message="Эту покупку нельзя связать с бонусным аккаунтом.",
                ), 409
            return render_template(
                "customer_portal_claim.html",
                claim=claim,
                message=None,
            )

        if not valid_portal_csrf():
            abort(400)

        customer_id = session["customer_id"]
        try:
            with db.session.begin():
                if db.engine.dialect.name == "sqlite":
                    db.session.execute(text("BEGIN IMMEDIATE"))
                customer = current_portal_customer()
                if customer is None:
                    clear_portal_session()
                    return redirect(url_for("customer_portal_login"))
                claim = models.GuestLoyaltyClaim.query.filter_by(
                    token_hash=token_hash
                ).first()
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                if (
                    claim is None
                    or not hmac.compare_digest(claim.token_hash, token_hash)
                    or claim.claimed_at is not None
                    or claim.expires_at <= now
                    or claim.points <= 0
                ):
                    raise PortalClaimError(
                        "Ссылка недействительна, уже использована или срок её действия истёк."
                    )
                sale = db.session.get(models.Sale, claim.sale_id)
                if (
                    sale is None
                    or sale.customer_id is not None
                    or sale.branch_id != claim.branch_id
                    or models.LoyaltyTransaction.query.filter_by(
                        sale_id=claim.sale_id
                    ).first() is not None
                ):
                    raise PortalClaimError(
                        "Эту покупку нельзя связать с бонусным аккаунтом."
                    )

                consumed = db.session.execute(
                    update(models.GuestLoyaltyClaim)
                    .where(
                        models.GuestLoyaltyClaim.id == claim.id,
                        models.GuestLoyaltyClaim.claimed_at.is_(None),
                        models.GuestLoyaltyClaim.expires_at > now,
                    )
                    .values(claimed_at=now)
                    .execution_options(synchronize_session=False)
                )
                if consumed.rowcount != 1:
                    raise PortalClaimError("Эта ссылка уже использована.")
                linked_sale = db.session.execute(
                    update(models.Sale)
                    .where(
                        models.Sale.id == sale.id,
                        models.Sale.customer_id.is_(None),
                        models.Sale.branch_id == claim.branch_id,
                    )
                    .values(customer_id=customer.id)
                    .execution_options(synchronize_session=False)
                )
                if linked_sale.rowcount != 1:
                    raise PortalClaimError(
                        "Эту покупку нельзя связать с бонусным аккаунтом."
                    )
                db.session.add(
                    models.LoyaltyTransaction(
                        customer_id=customer.id,
                        sale_id=sale.id,
                        branch_id=claim.branch_id,
                        transaction_type="earn",
                        points=claim.points,
                        operation_id=f"guest-sale-{sale.id}-earn",
                    )
                )
                db.session.flush()
        except PortalClaimError as error:
            db.session.rollback()
            return render_template(
                "customer_portal_claim.html",
                claim=None,
                message=str(error),
            ), 409
        except (IntegrityError, OperationalError):
            db.session.rollback()
            current_app.logger.info(
                "Customer loyalty claim conflicted for customer %s.",
                customer_id,
            )
            return render_template(
                "customer_portal_claim.html",
                claim=None,
                message="Не удалось получить баллы. Обновите страницу и проверьте баланс.",
            ), 409
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception(
                "Customer loyalty claim failed for customer %s.",
                customer_id,
            )
            return render_template(
                "customer_portal_claim.html",
                claim=None,
                message="Не удалось получить баллы. Попробуйте позже.",
            ), 500

        response = redirect(url_for("customer_portal_dashboard"))
        response.delete_cookie(
            "bms_pending_loyalty_claim",
            path="/portal",
            secure=(urlsplit(request.host_url).scheme == "https"),
            httponly=True,
            samesite="Lax",
        )
        flash(f"Начислено бонусных баллов: {claim.points}.", "success")
        return response

    @app.route("/sales/<int:sale_id>/receipt")
    @login_required
    @role_required("admin", "manager", "employee")
    def sales_receipt(sale_id):
        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        role = (user.role or "").lower()
        if role not in {"admin", "manager", "employee"}:
            return render_template("403.html", requested_path=request.path), 403

        sale = db.session.get(models.Sale, sale_id)
        if sale is None:
            abort(404)
        if role == "employee":
            employee_branch_id = models.resolve_employee_branch_id(user)
            if employee_branch_id is None or sale.branch_id != employee_branch_id:
                return render_template("403.html", requested_path=request.path), 403

        branch = db.session.get(models.Branch, sale.branch_id)
        seller = db.session.get(models.User, sale.created_by_user_id)
        customer = (
            db.session.get(models.Customer, sale.customer_id)
            if sale.customer_id is not None
            else None
        )
        sale_items = (
            db.session.query(models.SaleItem, models.Product)
            .join(
                models.Product,
                models.SaleItem.product_id == models.Product.id,
            )
            .filter(models.SaleItem.sale_id == sale.id)
            .order_by(models.SaleItem.id.asc())
            .all()
        )
        earned_points = 0
        customer_balance = None
        claim_qr_data_uri = None
        claim_points = 0
        claim_link_base_url = resolve_guest_claim_base_url()
        claim_link_configured = bool(claim_link_base_url)
        if customer is not None:
            earned_transaction = models.LoyaltyTransaction.query.filter_by(
                customer_id=customer.id,
                sale_id=sale.id,
                transaction_type="earn",
            ).first()
            if earned_transaction is not None:
                earned_points = earned_transaction.points
            customer_balance = (
                db.session.query(
                    db.func.coalesce(
                        db.func.sum(models.LoyaltyTransaction.points),
                        0,
                    )
                )
                .filter_by(customer_id=customer.id)
                .scalar()
            )
            redemption_transaction = models.LoyaltyTransaction.query.filter_by(
                customer_id=customer.id,
                sale_id=sale.id,
                transaction_type="redeem",
            ).first()
            redeemed_points = (
                abs(redemption_transaction.points)
                if redemption_transaction is not None
                else 0
            )
        elif claim_link_configured:
            redeemed_points = 0
            claim = models.GuestLoyaltyClaim.query.filter_by(
                sale_id=sale.id
            ).first()
            token = request.cookies.get(f"bms_guest_claim_{sale.id}")
            if (
                claim is not None
                and token is not None
                and re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is not None
                and hmac.compare_digest(claim.token_hash, hash_claim_token(token))
                and claim.claimed_at is None
                and claim.expires_at > datetime.now(timezone.utc).replace(tzinfo=None)
            ):
                claim_points = claim.points
                claim_url = (
                    f"{claim_link_base_url}/loyalty/claim#{token}"
                )
                claim_qr_data_uri = make_claim_qr_data_uri(claim_url)
        response = make_response(render_template(
            "sales_receipt.html",
            sale=sale,
            branch=branch,
            seller=seller,
            customer=customer,
            sale_items=sale_items,
            earned_points=earned_points,
            customer_balance=customer_balance,
            claim_qr_data_uri=claim_qr_data_uri,
            claim_points=claim_points,
            claim_link_configured=claim_link_configured,
            redeemed_points=redeemed_points if customer is not None else 0,
            amount_paid=sale.total_amount - (sale.discount or Decimal("0.00")),
        ))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def checkout_response(sale, claim, replayed=False):
        result = dict(sale.checkout_result)
        result["receipt_url"] = url_for("sales_receipt", sale_id=sale.id)
        token = None
        if claim is not None and claim.claimed_at is None:
            remaining = (claim.expires_at - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
            if remaining > 0:
                candidate = checkout_claim_token(app.secret_key, sale.id, sale.checkout_operation_id)
                if hmac.compare_digest(claim.token_hash, hash_claim_token(candidate)):
                    token = candidate
                    claim_base = resolve_guest_claim_base_url()
                    if claim_base:
                        result["guest_claim_qr_data_uri"] = make_claim_qr_data_uri(f"{claim_base}/loyalty/claim#{token}")
                        result["guest_claim_points"] = claim.points
                    else:
                        result["guest_claim_configuration_error"] = (
                            "QR-код временно недоступен: настройте BMS_PUBLIC_BASE_URL или откройте POS через доступный сети адрес."
                        )
        response = make_response(jsonify(success=True, **result), 201)
        response.headers["Cache-Control"] = "no-store"
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        if token is not None:
            response.set_cookie(
                f"bms_guest_claim_{sale.id}", token, max_age=max(1, int(remaining)),
                secure=bool(app.config["PUBLIC_BASE_URL"]) or request.is_secure,
                httponly=True, samesite="Strict", path=result["receipt_url"],
            )
        return response

    @app.route("/sales/checkout", methods=["POST"])
    @login_required
    @role_required("admin", "manager", "employee")
    def sales_checkout():
        class CheckoutError(ValueError):
            pass

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Некорректный запрос на оформление продажи."), 400

        items_payload = payload.get("items")
        if not isinstance(items_payload, list) or not items_payload:
            return jsonify(error="Корзина пуста."), 400
        if len(items_payload) > MAX_CART_ITEMS:
            return jsonify(error=f"В корзине может быть не больше {MAX_CART_ITEMS} позиций."), 400

        product_quantities = []
        seen_product_ids = set()
        for item in items_payload:
            if not isinstance(item, dict):
                return jsonify(error="Некорректный состав корзины."), 400

            product_id = item.get("product_id")
            quantity = item.get("quantity")
            if (
                type(product_id) is not int
                or product_id < 1
                or product_id > 0x7FFFFFFFFFFFFFFF
            ):
                return jsonify(error="В корзине указан некорректный товар."), 400
            if type(quantity) is not int or not 1 <= quantity <= MAX_STOCK_QUANTITY:
                return jsonify(error=f"Количество товара должно быть целым числом от 1 до {MAX_STOCK_QUANTITY}."), 400
            if product_id in seen_product_ids:
                return jsonify(error="Один и тот же товар указан в корзине несколько раз."), 400

            seen_product_ids.add(product_id)
            product_quantities.append((product_id, quantity))

        payment_method = payload.get("payment_method")
        if not isinstance(payment_method, str) or payment_method not in {
            "cash",
            "card",
        }:
            return jsonify(error="Выберите допустимый способ оплаты."), 400

        customer_id = payload.get("customer_id")
        if customer_id == "":
            customer_id = None
        if customer_id is not None and (
            type(customer_id) is not int
            or customer_id < 1
            or customer_id > 0x7FFFFFFFFFFFFFFF
        ):
            return jsonify(error="Выбранный клиент не найден."), 400
        redeem_points = payload.get("redeem_points", 0)
        if type(redeem_points) is not int or redeem_points < 0:
            return jsonify(error="Количество списываемых баллов должно быть целым неотрицательным числом."), 400
        if customer_id is None and redeem_points:
            return jsonify(error="Для списания бонусов необходимо выбрать клиента."), 400

        operation_id = payload.get("operation_id")
        if not isinstance(operation_id, str) or not re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", operation_id,
        ):
            return jsonify(error="Некорректный идентификатор операции. Обновите страницу кассы."), 400

        user_id = session.get("user_id")
        try:
            with db.session.begin():
                if db.engine.dialect.name == "sqlite":
                    # Reserve the write lock before reading stock, serializing competing checkouts.
                    db.session.execute(text("BEGIN IMMEDIATE"))

                user = db.session.get(models.User, user_id, with_for_update=db.engine.dialect.name != "sqlite")
                if not _staff_session_matches(user):
                    return _staff_login_required_response()

                role = (user.role or "").lower()
                if role == "employee":
                    branch_id = models.resolve_employee_branch_id(user)
                    if branch_id is None:
                        log_security_event("access_denied", "invalid_branch_assignment", user)
                        raise CheckoutError(
                            "Ваша учётная запись не связана с действующим сотрудником и филиалом. "
                            "Обратитесь к администратору."
                        )
                elif role in {"admin", "manager"}:
                    branch_id = payload.get("branch_id")
                    if (
                        type(branch_id) is not int
                        or branch_id < 1
                        or branch_id > 0x7FFFFFFFFFFFFFFF
                    ):
                        raise CheckoutError("Выберите существующий филиал.")
                else:
                    log_security_event("access_denied", "role_forbidden", user)
                    raise CheckoutError("У вас нет доступа к оформлению продаж.")

                branch = db.session.get(models.Branch, branch_id)
                if branch is None:
                    raise CheckoutError("Выбранный филиал не найден.")

                fingerprint = hashlib.sha256(json.dumps([
                    user.session_version, branch.id, customer_id, payment_method, redeem_points, sorted(product_quantities),
                ], separators=(",", ":")).encode("ascii")).hexdigest()
                existing_sale = models.Sale.query.filter_by(checkout_operation_id=operation_id).one_or_none()
                if existing_sale is not None:
                    if (existing_sale.created_by_user_id != user.id or existing_sale.branch_id != branch.id
                            or existing_sale.checkout_fingerprint != fingerprint):
                        return jsonify(error="Операция недоступна. Проверьте историю продаж перед повторным оформлением.",
                                       code="checkout_operation_conflict"), 409
                    return checkout_response(existing_sale, existing_sale.guest_loyalty_claim, replayed=True)

                customer = None
                if customer_id is not None:
                    customer = db.session.get(models.Customer, customer_id)
                    if customer is None:
                        raise CheckoutError("Выбранный клиент не найден.")

                product_ids = [product_id for product_id, _ in product_quantities]
                products = {
                    product.id: product
                    for product in models.Product.query.filter(
                        models.Product.id.in_(product_ids)
                    ).all()
                }
                if len(products) != len(product_ids):
                    raise CheckoutError("Один из товаров больше не существует.")

                branch_inventory = {
                    item.product_id: item
                    for item in models.BranchInventory.query.filter(
                        models.BranchInventory.branch_id == branch.id,
                        models.BranchInventory.product_id.in_(product_ids),
                    ).all()
                }
                if len(branch_inventory) != len(product_ids):
                    raise CheckoutError(
                        "Один из товаров не назначен в выбранный филиал."
                    )

                priced_items = []
                sale_total = Decimal("0.00")
                for product_id, quantity in product_quantities:
                    product = products[product_id]
                    inventory = branch_inventory[product_id]
                    unit_price = product.selling_price
                    if (
                        not isinstance(unit_price, Decimal)
                        or not unit_price.is_finite()
                        or unit_price < 0
                    ):
                        raise CheckoutError(
                            f"Для товара «{product.name}» указана некорректная цена."
                        )
                    if inventory.stock_quantity < quantity:
                        raise CheckoutError(
                            f"Недостаточно товара «{product.name}» на складе филиала."
                        )

                    line_total = unit_price * quantity
                    sale_total += line_total
                    priced_items.append(
                        (product, inventory, quantity, unit_price)
                    )

                customer_balance = 0
                if customer is not None:
                    customer_balance = int(
                        db.session.query(
                            db.func.coalesce(
                                db.func.sum(models.LoyaltyTransaction.points),
                                0,
                            )
                        )
                        .filter_by(customer_id=customer.id)
                        .scalar()
                        or 0
                    )
                maximum_redemption = (
                    calculate_redemption_limit(sale_total, customer_balance)
                    if customer is not None
                    else 0
                )
                if redeem_points > maximum_redemption:
                    raise CheckoutError(
                        "Сумма списания превышает доступный баланс или лимит 20% от покупки."
                    )
                amount_paid = sale_total - Decimal(redeem_points)
                sale = models.Sale(
                    branch_id=branch.id,
                    customer_id=customer.id if customer is not None else None,
                    total_amount=sale_total,
                    discount=Decimal(redeem_points),
                    payment_method=payment_method,
                    created_by_user_id=user.id,
                    checkout_operation_id=operation_id,
                    checkout_fingerprint=fingerprint,
                )
                db.session.add(sale)
                db.session.flush()

                stock_after_sale = []
                for product, inventory, quantity, unit_price in priced_items:
                    db.session.add(
                        models.SaleItem(
                            sale_id=sale.id,
                            product_id=product.id,
                            quantity=quantity,
                            unit_price=unit_price,
                        )
                    )

                    stock_result = db.session.execute(
                        update(models.BranchInventory)
                        .where(
                            models.BranchInventory.id == inventory.id,
                            models.BranchInventory.branch_id == branch.id,
                            models.BranchInventory.product_id == product.id,
                            models.BranchInventory.stock_quantity >= quantity,
                        )
                        .values(
                            stock_quantity=(
                                models.BranchInventory.stock_quantity - quantity
                            )
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if stock_result.rowcount != 1:
                        raise CheckoutError(
                            f"Недостаточно товара «{product.name}» на складе филиала."
                        )

                    db.session.expire(inventory, ["stock_quantity"])
                    db.session.add(
                        models.InventoryTransaction(
                            product_id=product.id,
                            branch_inventory_id=inventory.id,
                            transaction_type="sale_out",
                            quantity=quantity,
                            sale_id=sale.id,
                        )
                    )
                    sync_low_stock_notifications(inventory)
                    stock_after_sale.append(
                        {
                            "product_id": product.id,
                            "stock_quantity": inventory.stock_quantity,
                        }
                    )
                if customer is not None and redeem_points > 0:
                    existing_redemption = models.LoyaltyTransaction.query.filter_by(
                        customer_id=customer.id,
                        sale_id=sale.id,
                        transaction_type="redeem",
                    ).first()
                    if existing_redemption is None:
                        db.session.add(
                            models.LoyaltyTransaction(
                                customer_id=customer.id,
                                sale_id=sale.id,
                                branch_id=branch.id,
                                transaction_type="redeem",
                                points=-redeem_points,
                                operation_id=f"sale-{sale.id}-redeem",
                            )
                        )
                earned_points = (
                    calculate_earned_points(amount_paid)
                    if customer is not None
                    else 0
                )
                if customer is not None and earned_points > 0:
                    existing_earn = models.LoyaltyTransaction.query.filter_by(
                        customer_id=customer.id,
                        sale_id=sale.id,
                        transaction_type="earn",
                    ).first()
                    if existing_earn is None:
                        db.session.add(
                            models.LoyaltyTransaction(
                                customer_id=customer.id,
                                sale_id=sale.id,
                                branch_id=branch.id,
                                transaction_type="earn",
                                points=earned_points,
                                operation_id=f"sale-{sale.id}-earn",
                            )
                        )
                guest_claim = None
                if customer is not None:
                    customer_balance = customer_balance - redeem_points + earned_points
                elif customer is None:
                    sale_loyalty_transaction = (
                        models.LoyaltyTransaction.query.filter_by(
                            sale_id=sale.id
                        ).first()
                    )
                    if sale_loyalty_transaction is None:
                        claim_token = checkout_claim_token(app.secret_key, sale.id, operation_id)
                        ttl = timedelta(
                            days=app.config["LOYALTY_CLAIM_TTL_DAYS"]
                        )
                        guest_claim_points = calculate_earned_points(amount_paid)
                        guest_claim = models.GuestLoyaltyClaim(
                            sale_id=sale.id,
                            branch_id=branch.id,
                            token_hash=hash_claim_token(claim_token),
                            points=guest_claim_points,
                            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + ttl,
                        )
                        db.session.add(guest_claim)
                        db.session.flush()
                sale.checkout_result = {
                    "sale_id": sale.id,
                    "branch_id": branch.id,
                    "total_amount": format(sale_total, ".2f"),
                    "amount_paid": format(amount_paid, ".2f"),
                    "redeemed_points": redeem_points,
                    "earned_points": earned_points,
                    "customer_balance": customer_balance if customer is not None else None,
                    "stock": stock_after_sale,
                }
                add_audit(user, "sale_completed", "sale", sale.id, branch_id=branch.id,
                          after={"total_amount": sale_total, "amount_paid": amount_paid, "item_count": len(priced_items)})
                response = checkout_response(sale, guest_claim)
        except CheckoutError as error:
            db.session.rollback()
            return jsonify(error=str(error)), 400
        except OperationalError:
            db.session.rollback()
            current_app.logger.info(
                "POS checkout conflicted with another inventory transaction for user %s.",
                user_id,
            )
            return jsonify(
                error="Остаток изменился во время оформления. Обновите данные и повторите попытку."
            ), 409
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "POS checkout failed for authenticated user %s.",
                user_id,
            )
            return jsonify(
                error="Не удалось оформить продажу. Изменения не сохранены. Повторите попытку."
            ), 500

        return response

    @app.route("/customers")
    @login_required
    @role_required("admin", "manager", "employee")
    def customers():
        search_query = request.args.get("q", "").strip()
        customer_query = models.Customer.query
        if search_query:
            pattern = f"%{search_query}%"
            customer_query = customer_query.filter(
                or_(
                    models.Customer.name.ilike(pattern),
                    models.Customer.phone.ilike(pattern),
                    models.Customer.email.ilike(pattern),
                )
            )

        total_customers = customer_query.count()
        per_page = 25
        pages = max(1, (total_customers + per_page - 1) // per_page)
        requested_page = request.args.get("page", default=1, type=int) or 1
        page = min(max(requested_page, 1), pages)
        customer_rows = (
            customer_query.order_by(
                models.Customer.name.asc(),
                models.Customer.id.asc(),
            )
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )
        return render_template(
            "customers.html",
            customers=customer_rows,
            search_query=search_query,
            can_manage=(session.get("role") or "").lower()
            in {"admin", "manager"},
            page=page,
            pages=pages,
            total_customers=total_customers,
        )

    @app.route("/customers/new", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def customer_create():
        form_data = {"name": "", "phone": "", "email": ""}
        if request.method == "POST":
            for field in form_data:
                form_data[field] = request.form.get(field, "").strip()

            customer_data = validate_customer_form(form_data)
            if customer_data is not None:
                customer = models.Customer(
                    **customer_data,
                    registration_date=date.today(),
                )
                try:
                    db.session.add(customer)
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    flash(
                        "Клиент с таким номером телефона уже существует.",
                        "error",
                    )
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Failed to create customer."
                    )
                    flash(
                        "Не удалось создать клиента. Попробуйте ещё раз.",
                        "error",
                    )
                else:
                    flash("Клиент создан.", "success")
                    return redirect(
                        url_for("customer_detail", customer_id=customer.id)
                    )

        return render_template(
            "customer_form.html",
            form_data=form_data,
            mode="create",
        )

    @app.route("/customers/<int:customer_id>")
    @login_required
    @role_required("admin", "manager", "employee")
    def customer_detail(customer_id):
        customer = db.session.get(models.Customer, customer_id)
        if customer is None:
            flash("Клиент не найден.", "error")
            return redirect(url_for("customers"))

        sales_query = (
            db.session.query(models.Sale, models.Branch)
            .join(
                models.Branch,
                models.Sale.branch_id == models.Branch.id,
            )
            .filter(models.Sale.customer_id == customer.id)
        )
        if (session.get("role") or "").lower() == "employee":
            user = db.session.get(models.User, session.get("user_id"))
            employee_branch_id = models.resolve_employee_branch_id(user)
            if employee_branch_id is None:
                sales_query = sales_query.filter(models.Sale.id == -1)
            else:
                sales_query = sales_query.filter(
                    models.Sale.branch_id == employee_branch_id
                )
        purchase_rows = sales_query.order_by(
            models.Sale.created_at.desc(),
            models.Sale.id.desc(),
        ).all()

        return render_template(
            "customer_detail.html",
            customer=customer,
            purchase_rows=purchase_rows,
            can_manage=(session.get("role") or "").lower()
            in {"admin", "manager"},
        )

    @app.route(
        "/customers/<int:customer_id>/edit",
        methods=["GET", "POST"],
    )
    @login_required
    @role_required("admin", "manager")
    def customer_edit(customer_id):
        customer = db.session.get(models.Customer, customer_id)
        if customer is None:
            flash("Клиент не найден.", "error")
            return redirect(url_for("customers"))

        form_data = {
            "name": customer.name,
            "phone": customer.phone or "",
            "email": customer.email or "",
        }
        if request.method == "POST":
            for field in form_data:
                form_data[field] = request.form.get(field, "").strip()

            customer_data = validate_customer_form(
                form_data,
                current_customer_id=customer.id,
            )
            if customer_data is not None:
                for field, value in customer_data.items():
                    setattr(customer, field, value)
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    flash(
                        "Клиент с таким номером телефона уже существует.",
                        "error",
                    )
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Failed to update customer %s.",
                        customer_id,
                    )
                    flash(
                        "Не удалось сохранить изменения. Попробуйте ещё раз.",
                        "error",
                    )
                else:
                    flash("Данные клиента обновлены.", "success")
                    return redirect(
                        url_for(
                            "customer_detail",
                            customer_id=customer.id,
                        )
                    )

        return render_template(
            "customer_form.html",
            form_data=form_data,
            mode="edit",
            customer_id=customer.id,
        )

    @app.route("/customers/<int:customer_id>/delete", methods=["POST"])
    @login_required
    @role_required("admin", "manager")
    def customer_delete(customer_id):
        customer = db.session.get(models.Customer, customer_id)
        if customer is None:
            flash("Клиент не найден.", "error")
            return redirect(url_for("customers"))

        sale_exists = db.exists().where(
            models.Sale.customer_id == models.Customer.id
        )
        try:
            result = db.session.execute(
                db.delete(models.Customer).where(
                    models.Customer.id == customer_id,
                    ~sale_exists,
                )
            )
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash(
                "Нельзя удалить клиента: к нему привязана история покупок.",
                "error",
            )
            return redirect(
                url_for("customer_detail", customer_id=customer_id)
            )
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception(
                "Failed to delete customer %s.",
                customer_id,
            )
            flash(
                "Не удалось удалить клиента. Попробуйте ещё раз.",
                "error",
            )
            return redirect(
                url_for("customer_detail", customer_id=customer_id)
            )

        if result.rowcount != 1:
            flash(
                "Нельзя удалить клиента: к нему привязана история покупок.",
                "error",
            )
            return redirect(
                url_for("customer_detail", customer_id=customer_id)
            )

        flash("Клиент удалён.", "success")
        return redirect(url_for("customers"))

    @app.route("/expense-categories")
    @login_required
    @role_required("admin", "manager")
    def expense_categories():
        category_list = models.ExpenseCategory.query.order_by(
            models.ExpenseCategory.name.asc()
        ).all()
        return render_template(
            "expense_categories.html",
            categories=category_list,
        )

    @app.route("/expense-categories/create", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def expense_category_create():
        category_name = ""
        if request.method == "POST":
            category_name = request.form.get("name", "").strip()
            if not category_name:
                flash("Укажите название категории расходов.", "error")
            elif len(category_name) > 100:
                flash("Название категории не может превышать 100 символов.", "error")
            else:
                duplicate = models.ExpenseCategory.query.filter(
                    db.func.lower(models.ExpenseCategory.name)
                    == category_name.lower()
                ).first()
                if duplicate is not None:
                    flash("Такая категория расходов уже существует.", "error")
                else:
                    db.session.add(models.ExpenseCategory(name=category_name))
                    db.session.commit()
                    flash("Категория расходов создана.", "success")
                    return redirect(url_for("expense_categories"))
        return render_template(
            "expense_category_form.html",
            category=None,
            category_name=category_name,
            mode="create",
        )

    @app.route(
        "/expense-categories/<int:category_id>/edit",
        methods=["GET", "POST"],
    )
    @login_required
    @role_required("admin", "manager")
    def expense_category_edit(category_id):
        category = db.session.get(models.ExpenseCategory, category_id)
        if category is None:
            flash("Категория расходов не найдена.", "error")
            return redirect(url_for("expense_categories"))

        category_name = category.name
        if request.method == "POST":
            category_name = request.form.get("name", "").strip()
            if not category_name:
                flash("Укажите название категории расходов.", "error")
            elif len(category_name) > 100:
                flash("Название категории не может превышать 100 символов.", "error")
            else:
                duplicate = models.ExpenseCategory.query.filter(
                    db.func.lower(models.ExpenseCategory.name)
                    == category_name.lower(),
                    models.ExpenseCategory.id != category.id,
                ).first()
                if duplicate is not None:
                    flash("Такая категория расходов уже существует.", "error")
                else:
                    category.name = category_name
                    for expense in models.Expense.query.filter_by(category_id=category.id):
                        expense.category = category_name
                    db.session.commit()
                    flash("Категория расходов обновлена.", "success")
                    return redirect(url_for("expense_categories"))
        return render_template(
            "expense_category_form.html",
            category=category,
            category_name=category_name,
            mode="edit",
        )

    @app.route(
        "/expense-categories/<int:category_id>/delete",
        methods=["POST"],
    )
    @login_required
    @role_required("admin", "manager")
    def expense_category_delete(category_id):
        category = db.session.get(models.ExpenseCategory, category_id)
        if category is None:
            flash("Категория расходов не найдена.", "error")
            return redirect(url_for("expense_categories"))
        if models.Expense.query.filter_by(category_id=category.id).first() is not None:
            flash("Нельзя удалить категорию: она используется расходами.", "error")
            return redirect(url_for("expense_categories"))
        db.session.delete(category)
        db.session.commit()
        flash("Категория расходов удалена.", "success")
        return redirect(url_for("expense_categories"))

    @app.route("/expenses")
    @login_required
    @role_required("admin", "manager", "employee")
    def expenses():
        user = db.session.get(models.User, session.get("user_id"))
        role = (session.get("role") or "").lower()
        branches = models.Branch.query.order_by(models.Branch.name.asc()).all()
        categories = models.ExpenseCategory.query.order_by(models.ExpenseCategory.name.asc()).all()

        query = db.session.query(models.Expense, models.Branch, models.ExpenseCategory).join(
            models.Branch, models.Expense.branch_id == models.Branch.id
        ).outerjoin(
            models.ExpenseCategory,
            models.Expense.category_id == models.ExpenseCategory.id,
        )

        selected_branch = None
        if role == "employee":
            employee_branch_id = models.resolve_employee_branch_id(user)
            if employee_branch_id is None:
                return render_template("403.html", requested_path=request.path), 403
            selected_branch = db.session.get(models.Branch, employee_branch_id)
            if selected_branch is None:
                return render_template("403.html", requested_path=request.path), 403
            query = query.filter(models.Expense.branch_id == employee_branch_id)
        else:
            branch_value = request.args.get("branch_id", "").strip()
            if branch_value and branch_value != "all":
                try:
                    branch_id = parse_record_id(branch_value)
                except ValueError:
                    branch_id = None
                selected_branch = db.session.get(models.Branch, branch_id) if branch_id else None
                if selected_branch is None:
                    flash("Выбранный филиал не найден. Показаны все доступные филиалы.", "error")
                else:
                    query = query.filter(models.Expense.branch_id == selected_branch.id)

        date_from_value = request.args.get("date_from", "").strip()
        date_to_value = request.args.get("date_to", "").strip()
        try:
            date_from, date_to = parse_reporting_period(date_from_value, date_to_value)
        except ReportingDateError as error:
            flash(f"{error.localized} Показаны записи без фильтра по датам.", "error")
            date_from = date_to = None

        if date_from is not None:
            query = query.filter(models.Expense.date >= date_from)
        if date_to is not None:
            query = query.filter(models.Expense.date <= date_to)

        category_value = request.args.get("category_id", "").strip()
        selected_category = None
        if category_value:
            try:
                category_id = parse_record_id(category_value)
            except ValueError:
                category_id = None
            selected_category = db.session.get(models.ExpenseCategory, category_id) if category_id else None
            if selected_category is None:
                flash("Выбранная категория расходов не найдена.", "error")
            else:
                query = query.filter(models.Expense.category_id == selected_category.id)

        expense_rows = query.order_by(
            models.Expense.date.desc(),
            models.Expense.id.desc(),
        ).all()
        total_amount = sum(
            (row[0].amount for row in expense_rows),
            Decimal("0.00"),
        )
        financial_summary = calculate_financial_summary(
            date_from=date_from,
            date_to=date_to,
            branch_id=(selected_branch.id if selected_branch else None),
        )
        return render_template(
            "expenses.html",
            expense_rows=expense_rows,
            branches=branches if role in {"admin", "manager"} else [],
            categories=categories,
            selected_branch=selected_branch,
            selected_category=selected_category,
            can_select_branch=role in {"admin", "manager"},
            date_from_value=date_from_value,
            date_to_value=date_to_value,
            total_amount=total_amount,
            expense_count=len(expense_rows),
            financial_summary=financial_summary,
        )

    def expense_form_options():
        return (
            models.ExpenseCategory.query.order_by(models.ExpenseCategory.name.asc()).all(),
            models.Branch.query.order_by(models.Branch.name.asc()).all(),
        )

    def expense_amount_error(amount):
        if amount is None or not amount.is_finite() or amount <= 0:
            return "Сумма расхода должна быть больше нуля."
        if amount > MAX_MONEY_AMOUNT:
            return f"Сумма расхода не может превышать {MAX_MONEY_AMOUNT} сом."
        if amount != amount.quantize(Decimal("0.01")):
            return "Сумма расхода должна быть указана с точностью до двух знаков после запятой."
        return None

    @app.route("/expenses/new", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def expense_create():
        categories, branches = expense_form_options()
        form_data = {
            "date": business_today().isoformat(),
            "amount": "",
            "description": "",
            "category_id": "",
            "branch_id": "",
        }
        if request.method == "POST":
            form_data = {
                field: request.form.get(field, "").strip()
                for field in form_data
            }
            if form_data["date"] and len(form_data["date"]) <= 10:
                try:
                    parsed_date, _ = parse_reporting_period(form_data["date"], "")
                except ValueError:
                    parsed_date = None
            else:
                parsed_date = None
            try:
                amount = Decimal(form_data["amount"].replace(" ", ""))
            except (InvalidOperation, ValueError):
                amount = None
            category_id = optional_record_id(form_data["category_id"])
            branch_id = optional_record_id(form_data["branch_id"])
            category = db.session.get(models.ExpenseCategory, category_id) if category_id else None
            branch = db.session.get(models.Branch, branch_id) if branch_id else None

            errors = []
            if parsed_date is None:
                errors.append("Укажите корректную дату расхода.")
            amount_error = expense_amount_error(amount)
            if amount_error:
                errors.append(amount_error)
            if not form_data["description"]:
                errors.append("Укажите описание расхода.")
            elif len(form_data["description"]) > 255:
                errors.append("Описание расхода не может превышать 255 символов.")
            if category is None:
                errors.append("Выберите категорию расхода.")
            if branch is None:
                errors.append("Выберите существующий филиал.")
            if (session.get("role") or "").lower() == "manager" and not branches:
                errors.append("Сначала создайте филиал.")

            if not errors:
                expense = models.Expense(
                    date=parsed_date,
                    amount=amount,
                    description=form_data["description"],
                    category_id=category.id,
                    category=category.name,
                    branch_id=branch.id,
                )
                db.session.add(expense)
                db.session.flush()
                db.session.refresh(expense, ["amount"])
                audit("expense_created", "expense", expense, branch_id=branch.id,
                      after=audit_values(expense, "amount", "category_id", "date"))
                db.session.commit()
                flash("Расход создан.", "success")
                return redirect(url_for("expense_detail", expense_id=expense.id))
            for message in errors:
                flash(message, "error")
        return render_template(
            "expense_form.html",
            expense=form_data,
            categories=categories,
            branches=branches,
            mode="create",
        )

    @app.route("/expenses/<int:expense_id>")
    @login_required
    @role_required("admin", "manager", "employee")
    def expense_detail(expense_id):
        expense = db.session.get(models.Expense, expense_id)
        if expense is None:
            flash("Расход не найден.", "error")
            return redirect(url_for("expenses"))
        if not expense_access_allowed(expense):
            return render_template("403.html", requested_path=request.path), 403
        branch = db.session.get(models.Branch, expense.branch_id)
        category = db.session.get(models.ExpenseCategory, expense.category_id) if expense.category_id else None
        return render_template(
            "expense_detail.html",
            expense=expense,
            branch=branch,
            category=category,
        )

    def expense_access_allowed(expense):
        role = (session.get("role") or "").lower()
        if role in {"admin", "manager"}:
            return True
        if role != "employee":
            return False
        user = db.session.get(models.User, session.get("user_id"))
        employee_branch_id = models.resolve_employee_branch_id(user)
        return employee_branch_id == expense.branch_id

    @app.route("/expenses/<int:expense_id>/edit", methods=["GET", "POST"])
    @login_required
    @role_required("admin", "manager")
    def expense_edit(expense_id):
        expense = db.session.get(models.Expense, expense_id)
        if expense is None:
            flash("Расход не найден.", "error")
            return redirect(url_for("expenses"))
        categories, branches = expense_form_options()
        form_data = {
            "date": expense.date.isoformat(),
            "amount": format(expense.amount, "f"),
            "description": expense.description or "",
            "category_id": str(expense.category_id or ""),
            "branch_id": str(expense.branch_id),
        }
        if request.method == "POST":
            form_data = {field: request.form.get(field, "").strip() for field in form_data}
            try:
                parsed_date, _ = parse_reporting_period(form_data["date"], "")
            except ValueError:
                parsed_date = None
            try:
                amount = Decimal(form_data["amount"].replace(" ", ""))
            except (InvalidOperation, ValueError):
                amount = None
            category_id = optional_record_id(form_data["category_id"])
            branch_id = optional_record_id(form_data["branch_id"])
            category = db.session.get(models.ExpenseCategory, category_id) if category_id else None
            branch = db.session.get(models.Branch, branch_id) if branch_id else None

            errors = []
            if parsed_date is None:
                errors.append("Укажите корректную дату расхода.")
            amount_error = expense_amount_error(amount)
            if amount_error:
                errors.append(amount_error)
            if not form_data["description"]:
                errors.append("Укажите описание расхода.")
            elif len(form_data["description"]) > 255:
                errors.append("Описание расхода не может превышать 255 символов.")
            if category is None:
                errors.append("Выберите категорию расхода.")
            if branch is None:
                errors.append("Выберите существующий филиал.")

            if not errors:
                fields = ("branch_id", "amount", "category_id", "date")
                before = audit_values(expense, *fields)
                expense.date = parsed_date
                expense.amount = amount
                expense.description = form_data["description"]
                expense.category_id = category.id
                expense.category = category.name
                expense.branch_id = branch.id
                if db.session.is_modified(expense):
                    db.session.flush()
                    db.session.refresh(expense, ["amount"])
                    audit("expense_updated", "expense", expense, branch_id=branch.id,
                          before=before, after=audit_values(expense, *fields))
                db.session.commit()
                flash("Расход обновлён.", "success")
                return redirect(url_for("expense_detail", expense_id=expense.id))
            for message in errors:
                flash(message, "error")
        return render_template(
            "expense_form.html",
            expense=form_data,
            categories=categories,
            branches=branches,
            mode="edit",
            expense_id=expense.id,
        )

    @app.route("/expenses/<int:expense_id>/delete", methods=["POST"])
    @login_required
    @role_required("admin", "manager")
    def expense_delete(expense_id):
        expense = db.session.get(models.Expense, expense_id)
        if expense is None:
            flash("Расход не найден.", "error")
            return redirect(url_for("expenses"))
        audit("expense_deleted", "expense", expense, branch_id=expense.branch_id,
              before=audit_values(expense, "amount", "category_id", "date"))
        db.session.delete(expense)
        db.session.commit()
        flash("Расход удалён.", "success")
        return redirect(url_for("expenses"))

    @app.route("/branch-analytics")
    @login_required
    @role_required("admin", "manager", "employee")
    def analytics():
        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        role = (user.role or "").lower()
        if role == "employee":
            assigned_branch_id = models.resolve_employee_branch_id(user)
            if assigned_branch_id is None:
                return render_template("403.html", requested_path=request.path), 403
            authorized_branch_ids = [assigned_branch_id]
        elif role in {"admin", "manager"}:
            authorized_branch_ids = [
                branch.id for branch in models.Branch.query.order_by(models.Branch.name.asc()).all()
            ]
        else:
            return render_template("403.html", requested_path=request.path), 403

        today, date_from, date_to, start_value, end_value = dashboard_reporting_period()

        branch_performance = calculate_branch_performance(
            date_from=date_from,
            date_to=date_to,
            authorized_branch_ids=authorized_branch_ids,
        )
        target_progress = calculate_branch_target_progress(authorized_branch_ids, today)
        return render_template(
            "branch_analytics.html",
            branch_performance=branch_performance,
            target_progress=target_progress,
            can_edit_targets=(role == "admin"),
            current_progress_date=today.isoformat(),
            filter_start_date=start_value,
            filter_end_date=end_value,
        )

    @app.route("/branch-reports")
    @login_required
    @role_required("admin", "manager", "employee")
    def branch_sales_report():
        from app.branch_reports import (
            build_monthly_branch_comparison_workbook,
            build_monthly_branch_sales_workbook,
            calculate_monthly_branch_sales_comparison,
            calculate_monthly_branch_sales_report,
            resolve_report_period,
        )

        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))

        role = (user.role or "").lower()
        if role == "employee":
            assigned_branch_id = models.resolve_employee_branch_id(user)
            if assigned_branch_id is None:
                return render_template("403.html", requested_path=request.path), 403
            available_branches = models.Branch.query.filter_by(
                id=assigned_branch_id
            ).all()
        elif role in {"admin", "manager"}:
            available_branches = models.Branch.query.order_by(
                models.Branch.name.asc()
            ).all()
        else:
            return render_template("403.html", requested_path=request.path), 403

        today = business_today()
        month_value = request.args.get("month", today.strftime("%Y-%m")).strip()
        try:
            if len(month_value) != 7:
                raise ValueError
            report_month = date.fromisoformat(f"{month_value}-01")
            if report_month.strftime("%Y-%m") != month_value:
                raise ValueError
        except (TypeError, ValueError):
            return render_template(
                "branch_report.html",
                branches=available_branches,
                selected_branch_id=request.args.get("branch_id"),
                selected_month=month_value,
                selected_start_date=request.args.get("start_date", ""),
                selected_end_date=request.args.get("end_date", ""),
                report=None,
                comparison_report=None,
                error="Укажите месяц в формате ГГГГ-ММ.",
            ), 400

        start_date_value = request.args.get("start_date", "").strip()
        end_date_value = request.args.get("end_date", "").strip()
        start_date = None
        end_date = None
        if bool(start_date_value) != bool(end_date_value):
            return render_template(
                "branch_report.html",
                branches=available_branches,
                selected_branch_id=request.args.get("branch_id"),
                selected_month=month_value,
                selected_start_date=start_date_value,
                selected_end_date=end_date_value,
                report=None,
                comparison_report=None,
                error="Укажите обе даты периода: начало и конец.",
            ), 400
        try:
            start_date, end_date = parse_reporting_period(start_date_value, end_date_value)
            resolve_report_period(report_month.year, report_month.month, start_date, end_date)
        except ReportingDateError as error:
            return render_template(
                "branch_report.html",
                branches=available_branches,
                selected_branch_id=request.args.get("branch_id"),
                selected_month=month_value,
                selected_start_date=start_date_value,
                selected_end_date=end_date_value,
                report=None,
                comparison_report=None,
                error=error.localized,
            ), 400

        requested_branch_id = request.args.get("branch_id")
        comparison_requested = requested_branch_id == "all"
        selected_branch_id = None
        if role == "employee":
            selected_branch_id = assigned_branch_id
            if comparison_requested:
                selected_branch_id = "all"
            elif requested_branch_id is not None:
                try:
                    requested_id = parse_record_id(requested_branch_id)
                except (TypeError, ValueError):
                    return render_template(
                        "branch_report.html",
                        branches=available_branches,
                        selected_branch_id=selected_branch_id,
                        selected_month=month_value,
                        report=None,
                        comparison_report=None,
                        error="Некорректный филиал.",
                    ), 400
                if requested_id != assigned_branch_id:
                    return render_template(
                        "403.html", requested_path=request.path
                    ), 403
        elif comparison_requested:
            selected_branch_id = "all"
        elif requested_branch_id is not None:
            try:
                selected_branch_id = parse_record_id(requested_branch_id)
            except (TypeError, ValueError):
                return render_template(
                    "branch_report.html",
                    branches=available_branches,
                    selected_branch_id=None,
                    selected_month=month_value,
                    report=None,
                    comparison_report=None,
                    error="Некорректный филиал.",
                ), 400
            if selected_branch_id not in {branch.id for branch in available_branches}:
                return render_template(
                    "branch_report.html",
                    branches=available_branches,
                    selected_branch_id=None,
                    selected_month=month_value,
                    report=None,
                    comparison_report=None,
                    error="Выбранный филиал не найден.",
                ), 400
        elif available_branches:
            selected_branch_id = available_branches[0].id

        report = None
        comparison_report = None
        if comparison_requested and available_branches:
            comparison_report = calculate_monthly_branch_sales_comparison(
                available_branches,
                report_month.year,
                report_month.month,
                reporting_date=today,
                start_date=start_date,
                end_date=end_date,
            )
            if role == "employee":
                comparison_report["total_label"] = "Assigned Branch Total"
        elif selected_branch_id is not None:
            report = calculate_monthly_branch_sales_report(
                selected_branch_id,
                report_month.year,
                report_month.month,
                reporting_date=today,
                start_date=start_date,
                end_date=end_date,
            )

        if request.args.get("download") == "excel" and comparison_report is not None:
            workbook = build_monthly_branch_comparison_workbook(
                comparison_report, current_date=today
            )
            return send_file(
                workbook,
                as_attachment=True,
                download_name=(
                    (
                        f"branch-report-comparison-{start_date.isoformat()}-"
                        f"{end_date.isoformat()}.xlsx"
                    )
                    if start_date is not None
                    else (
                        f"branch-report-comparison-{report_month.year}-"
                        f"{report_month.month:02d}.xlsx"
                    )
                ),
                mimetype=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
            )

        if request.args.get("download") == "excel" and report is not None:
            workbook = build_monthly_branch_sales_workbook(report, current_date=today)
            return send_file(
                workbook,
                as_attachment=True,
                download_name=(
                    (
                        f"branch-report-{selected_branch_id}-"
                        f"{start_date.isoformat()}-{end_date.isoformat()}.xlsx"
                    )
                    if start_date is not None
                    else (
                        f"branch-report-{selected_branch_id}-"
                        f"{report_month.year}-{report_month.month:02d}.xlsx"
                    )
                ),
                mimetype=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
            )

        return render_template(
            "branch_report.html",
            branches=available_branches,
            selected_branch_id=selected_branch_id,
            selected_month=month_value,
            selected_start_date=start_date_value,
            selected_end_date=end_date_value,
            report=report,
            comparison_report=comparison_report,
            error=None,
            today=today,
            current_year=today.year,
            current_month=today.month,
        )

    @app.route("/branch-analytics/<int:branch_id>/targets", methods=["POST"])
    @login_required
    @role_required("admin")
    def update_branch_targets(branch_id):
        user = db.session.get(models.User, session.get("user_id"))
        if user is None:
            session.clear()
            flash("Сеанс завершён. Войдите в систему снова.", "error")
            return redirect(url_for("login"))
        if db.session.get(models.Branch, branch_id) is None:
            flash("Филиал не найден.", "error")
            return redirect(url_for("analytics"))
        try:
            update_branch_sales_targets(
                branch_id,
                request.form.get("daily_target", ""),
                None,
                user,
            )
        except (ValueError, PermissionError) as error:
            flash(str(error), "error")
            return redirect(url_for("analytics"))
        flash("Цели продаж филиала обновлены.", "success")
        return redirect(url_for("analytics"))

    return app
