import os
import secrets
import unittest
from uuid import uuid4
from datetime import date
from unittest.mock import patch

from werkzeug.security import check_password_hash, generate_password_hash

from app import create_app, db
from app.models import Branch, Employee, User
from staff_session import staff_form_token


class StaffAuthTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "ENVIRONMENT": "development",
            "SECRET_KEY": "staff-auth-test-key",
            "SQLALCHEMY_DATABASE_URI": "sqlite://",
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)

    def add_user(self, role="manager", active=True):
        with self.app.app_context():
            user = User(
                username=role, email=f"{role}@example.test",
                password_hash=generate_password_hash("test password"),
                role=role, is_active=active,
            )
            db.session.add(user)
            db.session.commit()
            return user.id, user.password_hash

    def login(self, identifier, password="test password", address="192.0.2.10", client=None):
        client = client or self.client
        response = client.post(
            "/login", data={"identifier": identifier, "password": password},
            headers={"X-CSRF-Token": staff_form_token(client)},
            environ_overrides={"REMOTE_ADDR": address},
        )
        if response.status_code == 302:
            client.environ_base["HTTP_X_CSRF_TOKEN"] = staff_form_token(client)
        return response

    def test_public_staff_registration_cannot_create_an_account(self):
        for role in ("admin", "manager", "employee"):
            with self.subTest(role=role):
                response = self.client.post("/register", data={
                    "username": role, "email": f"{role}@example.test", "role": role,
                    "password": "test password", "confirm_password": "test password",
                })
                self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.assertEqual(User.query.count(), 0)
        for path in ("/login", "/register"):
            page = self.client.get(path).get_data(as_text=True)
            self.assertNotIn('action="/register"', page)
            self.assertNotIn('href="/register"', page)
            self.assertIn('href="/portal/register"', page)
        self.assertEqual(self.client.get("/portal/register").status_code, 200)

    def test_authorized_cli_creates_staff_for_each_role(self):
        runner = self.app.test_cli_runner()
        for role in ("admin", "manager", "employee"):
            with self.subTest(role=role):
                command = ["create-admin"] if role == "admin" else ["create-admin", "--role", role]
                result = runner.invoke(
                    args=command,
                    input=f"operator-{role}\n{role}@example.test\ntest password\ntest password\n",
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertNotIn("test password", result.output)
                with self.app.app_context():
                    user = User.query.filter_by(username=f"operator-{role}").one()
                    self.assertEqual(user.role, role)
                    self.assertTrue(user.is_active)
                    self.assertTrue(check_password_hash(user.password_hash, "test password"))

    def test_existing_staff_can_log_in_without_changing_their_hashes(self):
        for role in ("admin", "manager", "employee"):
            with self.subTest(role=role):
                user_id, original_hash = self.add_user(role)
                for identifier in (f" {role.upper()} ", f"{role.upper()}@example.test"):
                    response = self.login(identifier)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers["Location"], "/")
                    with self.client.session_transaction() as session:
                        self.assertEqual((session["user_id"], session["role"]), (user_id, role))
                with self.app.app_context():
                    self.assertEqual(db.session.get(User, user_id).password_hash, original_hash)

    def test_unknown_wrong_and_inactive_credentials_receive_the_same_response(self):
        self.add_user()
        self.add_user("employee", active=False)
        with patch("app.check_password_hash", wraps=check_password_hash) as verify:
            wrong = self.login("manager", "wrong password")
            unknown = self.login("unknown")
            inactive = self.login("employee")
        self.assertEqual(verify.call_count, 3)
        self.assertEqual(wrong.status_code, unknown.status_code)
        self.assertEqual(wrong.status_code, inactive.status_code)
        self.assertEqual(wrong.data, unknown.data)
        self.assertEqual(wrong.data, inactive.data)
        self.assertIn("Неверные данные для входа.", wrong.get_data(as_text=True))
        with self.client.session_transaction() as session:
            self.assertNotIn("user_id", session)

    def test_login_bounds_inputs_and_body_before_authentication(self):
        self.add_user()
        with patch.object(db.session, "execute", side_effect=AssertionError("Unexpected account lookup")), \
                patch("app.check_password_hash") as verify:
            for identifier, password in (("", ""), ("x" * 255, ""), ("manager", "x" * 1025)):
                with self.subTest(identifier_length=len(identifier), password_length=len(password)):
                    response = self.login(identifier, password)
                    self.assertIn("Неверные данные для входа.", response.get_data(as_text=True))
            self.assertEqual(self.login("manager", "x" * 20_000).status_code, 413)
        verify.assert_not_called()

    def test_identifier_bucket_normalizes_case_and_recovers_after_window(self):
        self.add_user()
        self.app.config.update(STAFF_AUTH_RATE_LIMIT=2, STAFF_AUTH_RATE_WINDOW=60)
        with patch("app.time") as clock:
            clock.monotonic.return_value = 100
            self.assertEqual(self.login("MANAGER", "wrong").status_code, 200)
            self.assertEqual(self.login(" manager ", "wrong").status_code, 200)
            blocked = self.login("Manager")
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(blocked.headers["Retry-After"], "60")
            self.assertEqual(self.login("manager", address="192.0.2.11").status_code, 302)
            clock.monotonic.return_value = 160
            self.assertEqual(self.login("manager").status_code, 302)

    def test_ip_bucket_limits_attempts_across_identifiers(self):
        self.app.config.update(STAFF_AUTH_IP_RATE_LIMIT=2)
        with patch("app.check_password_hash", wraps=check_password_hash) as verify:
            self.assertEqual(self.login("one").status_code, 200)
            self.assertEqual(self.login("two").status_code, 200)
            self.assertEqual(self.login("three").status_code, 429)
        self.assertEqual(verify.call_count, 2)

    def test_persisted_role_applies_immediately_to_direct_page_and_json_access(self):
        user_id, _ = self.add_user("admin")
        self.assertEqual(self.login("admin").status_code, 302)
        self.assertEqual(self.client.get("/users").status_code, 200)
        with self.app.app_context():
            db.session.get(User, user_id).role = "manager"
            db.session.commit()
        denied = self.client.post(f"/users/{user_id}/toggle-active", json={})
        self.assertEqual(denied.status_code, 403)
        self.assertIn("error", denied.json)
        self.assertEqual(self.client.get("/users").status_code, 403)
        self.assertEqual(self.client.get("/profile").status_code, 200)
        with self.client.session_transaction() as session:
            self.assertEqual(session["role"], "manager")
        with self.app.app_context():
            db.session.get(User, user_id).role = "admin"
            db.session.commit()
        self.assertEqual(self.client.get("/users").status_code, 200)

    def test_active_check_and_revocation_survive_account_reactivation(self):
        user_id, _ = self.add_user()
        self.add_user("admin")
        operator = self.app.test_client()
        unopened_session = self.app.test_client()
        self.assertEqual(self.login("admin", client=operator).status_code, 302)
        for client in (self.client, unopened_session):
            self.assertEqual(self.login("manager", client=client).status_code, 302)
        path = f"/users/{user_id}/toggle-active"
        self.assertEqual(operator.post(path).status_code, 302)
        self.assertEqual(self.client.get("/profile").headers["Location"], "/login")
        self.assertEqual(operator.post(path).status_code, 302)
        self.assertEqual(unopened_session.post("/sales/checkout", json={}).status_code, 401)
        self.assertEqual(self.login("manager", client=unopened_session).status_code, 302)
        self.assertEqual(unopened_session.get("/profile").status_code, 200)

    def test_deletion_and_id_reuse_reject_old_staff_sessions(self):
        user_id, _ = self.add_user()
        second = self.app.test_client()
        self.assertEqual(self.login("manager").status_code, 302)
        self.assertEqual(self.login("manager", client=second).status_code, 302)
        with self.app.app_context():
            db.session.delete(db.session.get(User, user_id))
            db.session.commit()
        self.assertEqual(self.client.get("/profile").headers["Location"], "/login")
        with self.app.app_context():
            replacement = User(
                id=user_id, username="replacement", email="replacement@example.test",
                password_hash=generate_password_hash("test password"), role="manager",
            )
            db.session.add(replacement)
            db.session.commit()
        self.assertEqual(second.get("/profile").headers["Location"], "/login")

    def test_password_change_revokes_other_browser_sessions(self):
        self.add_user()
        other = self.app.test_client()
        self.assertEqual(self.login("manager").status_code, 302)
        self.assertEqual(self.login("manager", client=other).status_code, 302)
        response = self.client.post("/profile", data={
            "current_password": "test password", "new_password": "new test password",
            "confirm_new_password": "new test password",
        })
        self.assertEqual(response.headers["Location"], "/login")
        self.assertEqual(other.post("/sales/checkout", json={}).status_code, 401)
        self.assertEqual(self.login("manager").status_code, 200)
        self.assertEqual(self.login("manager", "new test password").status_code, 302)
        self.assertEqual(self.client.get("/profile").status_code, 200)

    def test_legacy_staff_cookie_without_version_requires_login(self):
        user_id, _ = self.add_user()
        with self.client.session_transaction() as session:
            session.update(user_id=user_id, role="manager")
        self.assertEqual(self.client.get("/profile").headers["Location"], "/login")

    def test_invalid_employee_assignments_cannot_access_branch_operations(self):
        user_id, _ = self.add_user("employee")
        self.assertEqual(self.login("employee").status_code, 302)
        with self.app.app_context():
            branch = Branch(name="Assigned branch", address="Test")
            db.session.add(branch)
            db.session.flush()
            employee = Employee(
                full_name="Employee", position="Staff", branch_id=branch.id,
                hire_date=date(2026, 1, 1), status="active",
            )
            db.session.add(employee)
            db.session.flush()
            employee_id, branch_id = employee.id, branch.id
            db.session.commit()

        for scenario in ("missing employee", "inactive employee", "missing branch"):
            with self.subTest(scenario=scenario):
                with self.app.app_context():
                    user = db.session.get(User, user_id)
                    employee = db.session.get(Employee, employee_id)
                    user.employee_id = None if scenario == "missing employee" else employee_id
                    employee.status = "inactive" if scenario == "inactive employee" else "active"
                    employee.branch_id = 999999 if scenario == "missing branch" else branch_id
                    db.session.commit()
                self.assertEqual(self.client.get("/products").status_code, 403)
                self.assertEqual(self.client.get("/branch-reports").status_code, 403)
                self.assertEqual(self.client.get("/profile").status_code, 200)
                response = self.client.post("/sales/checkout", json={
                    "operation_id": str(uuid4()),
                    "items": [{"product_id": 1, "quantity": 1}], "payment_method": "cash", "branch_id": branch_id,
                })
                self.assertEqual(response.status_code, 400)
                self.assertIn("филиалом", response.json["error"])


class ProductionSigningSecretTests(unittest.TestCase):
    def test_production_rejects_missing_and_weak_environment_secrets(self):
        for label, key in (
            ("missing", None), ("empty", ""), ("short", "short-test-key"),
            ("development", "dev-secret-key-change-me"), ("repeated", "Test-cycle-98#" * 4),
            ("placeholder", "replace-me-with-a-strong-production-signing-key"),
        ):
            with self.subTest(case=label), patch.dict(os.environ):
                if key is None:
                    os.environ.pop("BMS_SECRET_KEY", None)
                else:
                    os.environ["BMS_SECRET_KEY"] = key
                with self.assertRaisesRegex(ValueError, "BMS_SECRET_KEY") as error:
                    create_app({
                        "ENVIRONMENT": "production", "PUBLIC_BASE_URL": "https://bms.example.test",
                        "SECRET_KEY": secrets.token_urlsafe(48),
                    })
                if key:
                    self.assertNotIn(key, str(error.exception))

    def test_production_uses_generated_environment_secret(self):
        key = secrets.token_urlsafe(48)
        with patch.dict(os.environ, {
            "BMS_ENV": "production", "BMS_PUBLIC_BASE_URL": "https://bms.example.test", "BMS_SECRET_KEY": key,
        }):
            app = create_app({"SQLALCHEMY_DATABASE_URI": "sqlite://"})
        self.assertTrue(app.secret_key == key)
        self.assertTrue(app.config["SESSION_COOKIE_SECURE"])

    def test_development_still_starts_without_an_environment_secret(self):
        with patch.dict(os.environ, {"BMS_ENV": "development", "BMS_PUBLIC_BASE_URL": ""}):
            os.environ.pop("BMS_SECRET_KEY", None)
            app = create_app({"SQLALCHEMY_DATABASE_URI": "sqlite://"})
            restarted = create_app({"SQLALCHEMY_DATABASE_URI": "sqlite://"})
        self.assertTrue(app.secret_key)
        self.assertTrue(app.secret_key != restarted.secret_key)
