"""Issue a versioned session and CSRF token for staff test fixtures."""

import re
import secrets

from app import db
from app.models import User


def set_staff_session(app, client, user_id, *, role=None, base_url=None, send_staff_token=True):
    token = secrets.token_urlsafe(32)
    with app.app_context():
        user = db.session.get(User, user_id)
        identity = {
            "user_id": user.id, "username": user.username,
            "role": role or user.role, "staff_session_version": user.session_version,
            "staff_csrf_token": token,
        }
    with client.session_transaction(base_url=base_url) as session:
        session.clear()
        session.update(identity)
    if send_staff_token:
        client.environ_base["HTTP_X_CSRF_TOKEN"] = token


def staff_form_token(client, path="/login"):
    page = client.get(path)
    if page.status_code != 200:
        raise AssertionError(f"Could not load staff form at {path}: {page.status_code}")
    return re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))[1]
