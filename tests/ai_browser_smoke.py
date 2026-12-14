"""Optional Chromium integration regression for the dashboard and AI chat UI."""

import json
import logging
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app import create_app, db
from app.models import AuditLog, Branch, BranchInventory, Category, Product, Sale, SaleItem, User


CHROME = Path(os.environ.get("BMS_TEST_CHROME", "C:/Program Files/Google/Chrome/Application/chrome.exe"))


class BrowserPage:
    def __init__(self, socket, base_url):
        self.socket = socket
        self.base_url = base_url
        self.next_id = 0

    def command(self, method, **params):
        self.next_id += 1
        self.socket.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        while True:
            response = json.loads(self.socket.recv(timeout=12))
            if response.get("id") == self.next_id:
                if "error" in response:
                    raise AssertionError(response["error"])
                return response.get("result", {})

    def evaluate(self, expression):
        result = self.command("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in result:
            raise AssertionError(result["exceptionDetails"].get("text"))
        return result["result"].get("value")

    def wait(self, expression):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                if self.evaluate(expression):
                    return
            except AssertionError:
                pass
            time.sleep(.05)
        raise AssertionError(expression)

    def go(self, path):
        result = self.command("Page.navigate", url=self.base_url + path)
        if result.get("errorText"):
            raise AssertionError(result["errorText"])
        self.wait("document.readyState === 'complete' && location.href === " + json.dumps(self.base_url + path))

    def click(self, selector):
        self.evaluate("document.querySelector(" + json.dumps(selector) + ").click()")

    def fill(self, selector, value):
        self.evaluate("document.querySelector(" + json.dumps(selector) + ").value = " + json.dumps(value))

    def viewport(self, width):
        self.command("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
        self.wait(f"innerWidth === {width}")

    def key(self, key, code):
        for event in ("rawKeyDown", "keyUp"):
            self.command("Input.dispatchKeyEvent", type=event, key=key, code=key, windowsVirtualKeyCode=code)


@unittest.skipUnless(CHROME.is_file(), "Chrome is required for the optional browser check")
class DashboardAndChatBrowserTests(unittest.TestCase):
    def test_dashboard_links_and_mobile_chat_workflow(self):
        try:
            from websockets.sync.client import connect
        except ImportError:
            self.skipTest("The installed Gemini SDK needs to provide websockets")
        with tempfile.TemporaryDirectory(prefix="bms1251-browser-") as temporary:
            root = Path(temporary)
            app = create_app({
                "TESTING": True, "ENVIRONMENT": "development", "SECRET_KEY": "isolated-browser",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{(root / 'fixture.sqlite').as_posix()}",
                "PUBLIC_BASE_URL": None, "SESSION_COOKIE_SECURE": False,
            })
            with app.app_context():
                db.create_all()
                engine = db.engine
                branch = Branch(name="Browser test branch", address="Test")
                admin = User(username="browser-admin", email="browser@example.test", role="admin",
                             password_hash=generate_password_hash("isolated-browser-password"))
                category = Category(name="Synthetic")
                db.session.add_all([branch, admin, category])
                db.session.flush()
                product = Product(name="Out of stock marker", sku="BROWSER-1", category_id=category.id,
                                  branch_id=branch.id, purchase_price=5, selling_price=10)
                sale = Sale(branch_id=branch.id, total_amount=10, payment_method="cash",
                            created_at=datetime.now(timezone.utc).replace(tzinfo=None))
                db.session.add_all([product, sale])
                db.session.flush()
                db.session.add_all([
                    BranchInventory(branch=branch, product=product, stock_quantity=0, minimum_stock=2),
                    SaleItem(sale_id=sale.id, product_id=product.id, quantity=1, unit_price=10),
                    AuditLog(user_id=admin.id, actor_name=admin.username, action="sale_completed", object_type="sale",
                             branch_id=branch.id, description="Browser sale marker", created_at=datetime(2026, 12, 13, 18)),
                ])
                db.session.commit()

            logger = logging.getLogger("werkzeug")
            with patch.object(logger, "level", logging.ERROR):
                server = make_server("127.0.0.1", 0, app)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    self.run_browser(connect, root, f"http://127.0.0.1:{server.server_port}")
                finally:
                    server.shutdown()
                    thread.join()
                    server.server_close()
                    engine.dispose()

    def run_browser(self, connect, root, base_url):
        profile = root / "chrome-profile"
        chrome = subprocess.Popen([
            str(CHROME), "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run",
            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            port_file = profile / "DevToolsActivePort"
            for _ in range(100):
                if port_file.is_file():
                    break
                time.sleep(.1)
            port = port_file.read_text().splitlines()[0]
            with urlopen(Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")) as response:
                debugger_url = json.load(response)["webSocketDebuggerUrl"]
            gemini = Mock()
            gemini.models.generate_content.return_value = SimpleNamespace(text="**Ответ** для браузера.\n[[ADVICE]]")
            with connect(debugger_url) as socket, patch.dict(os.environ, {"GEMINI_API_KEY": "browser-mock-key"}), \
                    patch("app.ai_service._create_client", return_value=gemini):
                self.exercise_page(BrowserPage(socket, base_url))
        finally:
            chrome.terminate()
            chrome.wait(timeout=10)
            time.sleep(.8)

    def exercise_page(self, page):
        page.command("Page.enable")
        page.viewport(390)
        page.go("/login")
        page.fill("#login-identifier", "browser-admin")
        page.fill("#login-password", "isolated-browser-password")
        page.click("form button[type=submit]")
        page.wait("document.readyState === 'complete' && location.pathname === '/'")
        self.assertTrue(page.evaluate("document.querySelector('.activity-panel').textContent.includes('Browser sale marker')"))
        self.assertTrue(page.evaluate("!!document.querySelector('.dashboard-product-grid tbody tr')"))
        for width in (360, 390, 768, 1024, 1440):
            page.viewport(width)
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
                            f"Populated dashboard overflows at {width}px")
        page.viewport(390)
        page.click(".activity-panel a")
        page.wait("document.readyState === 'complete' && location.pathname === '/audit-log'")
        self.assertTrue(page.evaluate("document.body.textContent.includes('14.12.2026 00:00:00')"))
        page.go("/")
        page.click(".dashboard-low-stock-card a")
        page.wait("document.readyState === 'complete' && location.search.includes('low_stock=1')")
        self.assertTrue(page.evaluate("document.querySelector('input[name=low_stock]').checked"))
        page.go("/ai-assistant")
        page.wait("document.querySelector('.ai-history-status').textContent.includes('Сохранённых')")
        page.evaluate("document.querySelector('.ai-new-chat').focus()")
        self.assertFalse(page.evaluate("document.activeElement.matches('.ai-new-chat')"))
        page.click("#ai-history-toggle")
        self.assertTrue(page.evaluate("document.activeElement.matches('.ai-new-chat')"))
        page.key("Escape", 27)
        self.assertTrue(page.evaluate("document.activeElement.id === 'ai-history-toggle' && document.getElementById('ai-history').hidden"))

        page.fill("#ai-question", "Как продвигать магазин?")
        page.click("#ai-question-form button[type=submit]")
        page.wait("document.querySelectorAll('.ai-transcript .ai-message').length === 2 && document.querySelector('.ai-loading').hidden")
        self.assertTrue(page.evaluate("document.querySelector('.ai-transcript p strong').textContent === 'Ответ'"))
        self.assertTrue(page.evaluate("document.querySelector('.ai-chat-list h3').textContent === 'Сегодня'"))
        chat_path = page.evaluate("location.pathname + location.search")
        page.go(chat_path)
        page.wait("document.querySelectorAll('.ai-transcript .ai-message').length === 2")
        for width in (360, 390, 768, 1024, 1440):
            page.viewport(width)
            page.wait(f"document.getElementById('ai-history').hidden === {str(width <= 920).lower()}")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

        # Use the native dialog decisions supplied by a test operator.
        page.evaluate("window.prompt = () => 'Переименованный чат'; window.confirm = () => true")
        page.click(".ai-rename-chat")
        page.wait("document.querySelector('.ai-chat-list button').textContent === 'Переименованный чат'")
        page.click(".ai-delete-chat")
        page.wait("document.querySelectorAll('.ai-chat-list button').length === 0 && !location.search")


if __name__ == "__main__":
    unittest.main()
