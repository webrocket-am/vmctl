import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import vmctl


CONFIG = {"host": {"libvirt_uri": "qemu+ssh://root@beer/system"},
          "netbox": {"key": "host-token", "url": "https://netbox.example"}}


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        for name, kwargs in (
            ("vmctl.load_config", {"return_value": CONFIG}),
            ("vmctl.has_netbox_key", {"side_effect": AssertionError("console must not consult NetBox")}),
            ("vmctl._request", {"side_effect": AssertionError("console must not request NetBox")}),
        ):
            patcher = patch(name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *arguments):
        args = vmctl.build_parser().parse_args(list(arguments))
        with patch("vmctl.parse_args", return_value=args):
            return vmctl.main()

    def test_console_uses_configured_uri_and_inherits_terminal_streams_without_netbox(self):
        with patch("vmctl.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(self.main("console", "vpn-1"), 0)
        run.assert_called_once_with(
            ["virsh", "-c", CONFIG["host"]["libvirt_uri"], "console", "vpn-1"], check=False)

    def test_dry_run_prints_command_without_opening_console(self):
        with patch("vmctl.subprocess.run") as run, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.main("--dry-run", "console", "vpn-1"), 0)
        run.assert_not_called()
        self.assertEqual(output.getvalue(), "virsh -c qemu+ssh://root@beer/system console vpn-1\n")

    def test_console_propagates_virsh_failure(self):
        with patch("vmctl.subprocess.run", return_value=SimpleNamespace(returncode=7)), \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.main("console", "vpn-1"), 7)
        self.assertEqual(errors.getvalue(), "")

    def test_missing_virsh_returns_127(self):
        with patch("vmctl.subprocess.run", side_effect=FileNotFoundError("virsh")), \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.main("console", "vpn-1"), 127)
        self.assertIn("virsh is not installed", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
