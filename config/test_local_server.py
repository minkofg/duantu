from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from django.core.management import get_commands
from django.test import SimpleTestCase

from .local_server import port_is_serving, server_lease


class LocalServerGuardTests(SimpleTestCase):
    def test_all_runserver_entry_points_resolve_to_project_guard(self):
        self.assertEqual(get_commands()["runserver"], "config")

    def test_another_process_is_rejected_until_lease_is_released(self):
        with tempfile.TemporaryDirectory(prefix="local-server-lease-") as root:
            code = "from config.local_server import server_lease; import sys\nwith server_lease(sys.argv[1], 18888): print('acquired')"
            args = [sys.executable, "-B", "-X", "utf8", "-c", code, root]
            with server_lease(root, 18888):
                result = subprocess.run(args, cwd=Path(__file__).resolve().parent.parent,
                    capture_output=True, encoding="utf-8", timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("已有服务", result.stderr)
            result = subprocess.run(args, cwd=Path(__file__).resolve().parent.parent,
                capture_output=True, encoding="utf-8", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_listener_is_detected_even_without_project_lease(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            self.assertTrue(port_is_serving("127.0.0.1", server.getsockname()[1]))
