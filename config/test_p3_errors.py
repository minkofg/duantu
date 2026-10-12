import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import get_resolver

from .management.commands.runserver import Command
from .runtime_settings import load_secret_key
from django.core.exceptions import ImproperlyConfigured


class CsrfCompatibilityTests(TestCase):
    def test_csrf_failure_stays_forbidden_without_developer_instructions(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post("/accounts/register/", {"username": "p3-no-token"})
        self.assertEqual(response.status_code, 403)
        self.assertIn("重新打开", response.content.decode("utf-8"))
        self.assertNotIn(b"DEBUG", response.content)
        self.assertNotIn(b"Traceback", response.content)


class ErrorAndStaticTests(SimpleTestCase):
    def test_generated_local_key_is_stable_and_weak_environment_key_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="p3-signing-key-") as root:
            with patch.dict(os.environ, {"DJANGO_SECRET_KEY": ""}):
                first = load_secret_key(root)
                second = load_secret_key(root)
                self.assertTrue(first == second)
                self.assertGreaterEqual(len(first), 50)
            with patch.dict(os.environ, {"DJANGO_SECRET_KEY": "django-insecure-demo" * 4}):
                with self.assertRaises(ImproperlyConfigured): load_secret_key(root)

    def test_existing_trial_key_is_preserved_in_the_stable_config_directory(self):
        with tempfile.TemporaryDirectory(prefix="p3-key-migration-") as root:
            legacy = Path(root) / ".local-run/remote-trial/django-key"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("opaque-local-test-key-" * 4, encoding="ascii")
            with patch.dict(os.environ, {"DJANGO_SECRET_KEY": ""}):
                before = load_secret_key(root)
                legacy.unlink()
                self.assertTrue(load_secret_key(root) == before)
            self.assertTrue((Path(root) / "secrets/django.key").is_file())

    def response(self, path, *, debug=False):
        statuses = []
        with override_settings(DEBUG=debug):
            handler = Command().get_handler(use_static_handler=True, insecure_serving=False)
            environ = RequestFactory().get(path).environ
            result = handler(environ, lambda status, headers: statuses.append(status))
            try: body = b"".join(result)
            finally:
                if hasattr(result, "close"): result.close()
        return int(statuses[0].split()[0]), body

    def test_local_static_assets_still_work_with_debug_off(self):
        status, body = self.response("/static/travel/tokens.css")
        self.assertEqual(status, 200)
        self.assertIn(b"--brand-primary", body)

    def test_static_traversal_is_a_404_not_an_uncaught_500(self):
        for path in ("/static/../../config/settings.py", "/static/..%2f..%2fconfig/settings.py"):
            with self.subTest(path=path):
                status, body = self.response(path, debug=True)
                self.assertEqual(status, 404)
                self.assertNotIn(b"Traceback", body)
                self.assertNotIn(b"INSTALLED_APPS =", body)

    def test_default_settings_do_not_enable_debug_or_embed_the_demo_key(self):
        environment = dict(os.environ)
        environment.pop("DJANGO_DEBUG", None)
        result = subprocess.run([sys.executable, "-B", "-c", "import config.settings as s; print(s.DEBUG, s.SECRET_KEY.startswith('django-insecure-'))"],
            cwd=Path(__file__).resolve().parent.parent, env=environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False False")

    def test_error_pages_do_not_need_database_or_echo_the_exception(self):
        factory = RequestFactory()
        for status, text in ((400, "请求无法处理"), (403, "无权访问"), (404, "页面不存在"), (500, "暂时无法完成请求")):
            handler = get_resolver().resolve_error_handler(status)
            args = (factory.get("/missing/"),) if status == 500 else (factory.get("/missing/"), Exception("PRIVATE_EXCEPTION_DETAIL"))
            response = handler(*args)
            self.assertEqual(response.status_code, status)
            self.assertIn(text, response.content.decode("utf-8"))
            self.assertNotIn(b"PRIVATE_EXCEPTION_DETAIL", response.content)
