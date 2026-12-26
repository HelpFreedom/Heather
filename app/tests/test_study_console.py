import socket
import sys
import unittest
from unittest.mock import patch

from heather import study_console as console


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    def test_only_public_data_and_stdin_commands_are_allowed(self):
        self.assertEqual(console.command("jq -c '.rows | .[:3]'"), ["jq", "-c", ".rows | .[:3]"])
        for value in ("curl example.org", "cat /etc/passwd", "jq . /tmp/file",
                      "jq --slurpfile x test .", "head -n 10 ; id", "cat > /tmp/result"):
            self.assertFalse(console.command(value), value)
        for url in ("http://example.org/file", "https://127.0.0.1/a", "https://example.org/a?token=abc",
                    "https://example.org/a?" + "&".join("a=1" for _ in range(41)),
                    "https://example.org/a?q=owner%40example.org", "https://user@example.org/a"):
            self.assertFalse(console.dataset_url(url), url)
        self.assertEqual(console.dataset_url("https://example.org/data.csv?page=3"),
                         "https://example.org/data.csv?page=3")

    def test_mixed_public_and_private_dns_is_rejected_before_connection(self):
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
                     for ip in ("8.8.8.8", "127.0.0.1")]
        with (patch.object(console.socket, "getaddrinfo", return_value=addresses),
              patch.object(console, "_connection") as connect):
            self.assertEqual(console._download("https://example.org/file"), 3)
        connect.assert_not_called()

    async def test_subprocess_output_and_execution_time_are_bounded(self):
        code, output = await console._process(
            [sys.executable, "-c", "print('x' * 1000)"], limit=40, timeout=2)
        self.assertIsNone(code)
        self.assertEqual(output, b"x" * 40)
        with self.assertRaises(TimeoutError):
            await console._process([sys.executable, "-c", "import time; time.sleep(30)"], limit=40, timeout=.15)
