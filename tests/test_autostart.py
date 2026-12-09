import contextlib
import copy
import io
import subprocess
import unittest
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import patch

import vmctl
from netbox import NetBoxError


class AutostartSyncTests(unittest.TestCase):
    def setUp(self):
        self.config = {"host": {"libvirt_uri": "qemu+ssh://root@beer/system"},
                       "netbox": {"key": "host-token"}}
        self.uuid = "00000000-0000-4000-8000-000000000001"
        self.record = {"id": 1, "name": "guest", "serial": self.uuid, "vcpus": 2, "memory": 2048,
                       "disk": 20480, "description": "", "status": {"value": "staged"},
                       "start_on_boot": {"value": "on", "label": "On"},
                       "local_context_data": {"vmctl": {"version": 5, "source": "existing"}}}
        self.spec = {"name": "guest", "source": "existing", "uuid": self.uuid, "vcpus": 2,
                     "memory_mb": 2048, "description": "", "display": {"type": "none"},
                     "disks": [{"name": "guest", "path": "/images/guest.qcow2", "size_mb": 20480}],
                     "mounted_media": [], "interfaces": []}
        self.enabled = False
        self.state = "running"
        self.apply = True
        self.fail_command = False
        self.events = []
        self.commands = []
        self.writes = []
        self.output, self.errors = io.StringIO(), io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.errors)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)
        for name, kwargs in (
            ("vmctl.find_device", {"return_value": (10, 4)}),
            ("vmctl.get_vm", {"return_value": self.record}),
            ("vmctl.list_vms", {"return_value": [self.record]}),
            ("vmctl.local_names", {"return_value": ["guest"]}),
            ("vmctl.local_uuid", {"return_value": self.uuid}),
            ("vmctl.vm_interfaces", {"return_value": []}),
            ("vmctl.local_spec_from_netbox", {"side_effect": lambda *args: dict(self.spec)}),
            ("vmctl.verify_local_vm", {}),
            ("vmctl.redefine_vm", {"side_effect": AssertionError("autostart must not redefine XML")}),
            ("vmctl.create_vm", {"side_effect": AssertionError("autostart must not deploy a VM")}),
            ("vmctl.patch_vm", {"side_effect": self.write_netbox}),
            ("vmctl.subprocess.run", {"side_effect": self.run_command}),
            ("vmctl.inspect_vm", {"side_effect": self.local_view}),
            ("vmctl.inspect_definition", {"return_value": self.spec}),
            ("vmctl.inspect_display", {"return_value": {"type": "none"}}),
        ):
            patcher = patch(name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_command(self, command, **kwargs):
        self.commands.append((command, kwargs))
        if command[3] == "dominfo":
            return SimpleNamespace(stdout=f"Autostart: {'enable' if self.enabled else 'disable'}\n")
        if command[3] == "domstate":
            return SimpleNamespace(stdout=self.state)
        if command[3] == "autostart":
            self.events.append("virsh")
            if self.fail_command:
                raise subprocess.CalledProcessError(1, command, stderr="injected failure")
            if self.apply:
                self.enabled = "--disable" not in command
            return SimpleNamespace(returncode=0)
        raise AssertionError(command)

    def write_netbox(self, config, object_id, changes):
        self.events.append("netbox")
        self.writes.append(copy.deepcopy(changes))
        self.record.update({key: value for key, value in changes.items() if key != "changelog_message"})

    def local_view(self, *args):
        return {**self.spec, "status": "active" if self.state == "running" else "offline",
                "autostart": self.enabled, "disk_mb": 20480, "disk_paths": ["/images/guest.qcow2"]}

    def sync(self, dry_run=False):
        return vmctl.provision_command(self.config, Namespace(
            command="sync", vm="guest", dry_run=dry_run, purge=False))

    def autostart_commands(self):
        return [command for command, _ in self.commands if command[3] == "autostart"]

    def test_sync_applies_on_and_off_for_running_and_stopped_guests_without_xml_changes(self):
        for mode in ("on", "off"):
            for state in ("running", "shut off"):
                for nested in (True, False):
                    with self.subTest(mode=mode, state=state, nested=nested):
                        self.record["start_on_boot"] = {"value": mode} if nested else mode
                        self.enabled = mode != "on"
                        self.state = state
                        self.events.clear()
                        self.commands.clear()
                        self.writes.clear()
                        self.assertEqual(self.sync(), 0)
                        self.assertEqual(self.enabled, mode == "on")
                        self.assertEqual(self.events, ["netbox", "virsh"])
                        self.assertEqual(self.writes[0]["start_on_boot"], mode)
                        expected = ["virsh", "-c", self.config["host"]["libvirt_uri"], "autostart"]
                        if mode == "off":
                            expected.append("--disable")
                        self.assertEqual(self.autostart_commands(), [expected + ["guest"]])
                        reads = [kwargs for command, kwargs in self.commands if command[3] == "dominfo"]
                        self.assertEqual(len(reads), 2)
                        self.assertTrue(all(kwargs["env"]["LC_ALL"] == "C" for kwargs in reads))

    def test_successful_sync_clears_check_autostart_difference_and_repeated_sync_is_read_only(self):
        self.assertEqual(vmctl.check_vm(self.config, "guest"), 1)
        self.assertIn("Расхождение NetBox: Автозапуск", self.output.getvalue())
        self.assertEqual(self.sync(), 0)
        self.output.seek(0)
        self.output.truncate()
        self.assertEqual(vmctl.check_vm(self.config, "guest"), 0)
        self.assertIn("Состояния согласованы", self.output.getvalue())
        self.assertEqual(self.sync(), 0)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(len(self.autostart_commands()), 1)

    def test_dry_run_plans_both_directions_without_writing_netbox_or_changing_libvirt(self):
        for mode in ("on", "off"):
            with self.subTest(mode=mode):
                self.record["start_on_boot"] = mode
                self.enabled = mode != "on"
                snapshot = copy.deepcopy(self.record)
                self.output.seek(0)
                self.output.truncate()
                self.assertEqual(self.sync(dry_run=True), 0)
                self.assertEqual(self.record, snapshot)
                self.assertEqual(self.enabled, mode != "on")
                self.assertEqual(self.writes, [])
                self.assertEqual(self.autostart_commands(), [])
                self.assertIn("autostart " + ("--disable " if mode == "off" else "") + "guest", self.output.getvalue())

    def test_netbox_failure_prevents_local_autostart_change(self):
        with patch("vmctl.patch_vm", side_effect=NetBoxError("HTTP 403")):
            self.assertEqual(self.sync(), 1)
        self.assertFalse(self.enabled)
        self.assertEqual(self.autostart_commands(), [])

    def test_virsh_failure_is_reported_and_same_sync_can_be_retried(self):
        self.fail_command = True
        self.assertEqual(self.sync(), 1)
        self.assertFalse(self.enabled)
        self.fail_command = False
        self.assertEqual(self.sync(), 0)
        self.assertTrue(self.enabled)

    def test_successful_command_that_does_not_apply_flag_is_not_reported_as_synced(self):
        self.apply = False
        self.assertEqual(self.sync(), 1)
        self.assertIn("still differs", self.errors.getvalue())
        self.assertNotIn("Local VM matches NetBox", self.output.getvalue())
        self.assertFalse(self.enabled)

    def test_unreadable_local_autostart_stops_before_changes(self):
        with patch("inventory._virsh", return_value="Name: guest\n"):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.autostart_commands(), [])
        self.assertIn("cannot read autostart state", self.errors.getvalue())

    def test_missing_setting_is_not_treated_as_off(self):
        self.record.pop("start_on_boot")
        self.enabled = True
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.autostart_commands(), [])
        self.assertEqual(vmctl.check_vm(self.config, "guest"), 0)
        self.assertRegex(self.output.getvalue(), r"Автозапуск\s+—\s+да\s+—")

    def test_last_state_fails_before_changes_and_is_not_misrepresented_as_off_in_check(self):
        self.record["start_on_boot"] = {"value": "laststate", "label": "Last State"}
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                self.assertEqual(self.sync(dry_run=dry_run), 1)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.commands, [])
        self.assertEqual(vmctl.check_vm(self.config, "guest"), 1)
        self.assertIn("laststate (не поддерживается)", self.output.getvalue())
        self.assertIn("Last State не поддерживается", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
