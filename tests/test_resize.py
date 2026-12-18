import contextlib
import copy
import fcntl
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import vmctl
import vmcreate
import vmdelete
import vmresize
from netbox import NetBoxError


MIB = 1024**2


class ResizeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        self.uuid = "00000000-0000-4000-8000-000000000001"
        self.config = {"host": {"libvirt_uri": "qemu:///system"}, "netbox": {"key": "host-token"},
                       "storage": {"directory": str(self.project)}}
        self.paths = [self.project / "guest.qcow2", self.project / "guest-data.raw"]
        for path in self.paths:
            path.touch()
        self.vm = {"name": "guest", "uuid": self.uuid, "source": "existing", "disks": [
            {"name": "guest" if index == 0 else "data", "path": str(path), "size_mb": 16}
            for index, path in enumerate(self.paths)]}
        self.record = {"id": 1, "name": "guest", "serial": self.uuid, "status": "active",
                       "local_context_data": {"vmctl": {"version": 5, "source": "existing"}}}
        self.images = {str(path): {"format": "qcow2" if index == 0 else "raw", "virtual-size": 8 * MIB}
                       for index, path in enumerate(self.paths)}
        self.state = "running"
        self.snapshots = ""
        self.other_path = None
        self.live_mismatch = False
        self.readonly = False
        self.block = False
        self.wont_stop = False
        self.shutdown_states = []
        self.fail_path = None
        self.fail_start = False
        self.bad_live_size = False
        self.ignore_growth = False
        self.started = False
        self.commands = []
        self.events = []
        self.writes = []
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        for name, kwargs in (
            ("vmresize.subprocess.run", {"side_effect": self.run_command}),
            ("vmresize.local_names", {"side_effect": lambda config: ["guest", *(["other"] if self.other_path else [])]}),
            ("vmresize.patch_vm", {"side_effect": self.patch_netbox}),
            ("vmresize.shutil.which", {"return_value": "/usr/bin/tool"}),
        ):
            patcher = patch(name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def xml(self, other=False, live=False):
        root = ET.Element("domain")
        ET.SubElement(root, "uuid").text = self.uuid
        devices = ET.SubElement(root, "devices")
        for index, path in enumerate([self.other_path] if other else self.paths):
            disk = ET.SubElement(devices, "disk", {"type": "block" if self.block and not other else "file", "device": "disk"})
            ET.SubElement(disk, "driver", {"name": "qemu", "type": "qcow2" if index == 0 else "raw"})
            value = str(path) + ".changed" if live and self.live_mismatch and index == 0 else str(path)
            ET.SubElement(disk, "source", {"file": value})
            ET.SubElement(disk, "target", {"dev": "vda" if index == 0 else "vdb"})
            if self.readonly and not other:
                ET.SubElement(disk, "readonly")
        cdrom = ET.SubElement(devices, "disk", {"type": "file", "device": "cdrom"})
        ET.SubElement(cdrom, "source", {"file": "/images-ro/install.iso"})
        ET.SubElement(devices, "graphics", {"type": "vnc", "passwd": "DO_NOT_STORE_THIS"})
        return ET.tostring(root, encoding="unicode")

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        if command[0] == "virsh":
            action = command[3]
            if action == "domstate":
                state = self.state
                if state == "in shutdown" and self.shutdown_states:
                    self.state = self.shutdown_states.pop(0)
                return SimpleNamespace(stdout=state)
            if action == "dumpxml":
                return SimpleNamespace(stdout=self.xml(other=command[-1] == "other", live="--inactive" not in command))
            if action == "snapshot-list":
                return SimpleNamespace(stdout=self.snapshots)
            if action == "domblkinfo":
                index = 0 if command[-1] == "vda" else 1
                size = self.images[str(self.paths[index])]["virtual-size"]
                if self.started and self.bad_live_size:
                    size -= MIB
                return SimpleNamespace(stdout=f"Capacity: {size}\n")
            if action == "shutdown":
                self.events.append("shutdown")
                if self.shutdown_states:
                    self.state = self.shutdown_states.pop(0)
                elif not self.wont_stop:
                    self.state = "shut off"
                return SimpleNamespace(stdout="")
            if action == "start":
                self.events.append("start")
                if self.fail_start:
                    raise subprocess.CalledProcessError(1, command, stderr="injected start failure")
                self.state = "running"
                self.started = True
                return SimpleNamespace(stdout="")
            raise AssertionError(command)
        self.assertEqual(command[0], "qemu-img")
        self.assertEqual(self.state, "shut off", "qemu-img must never open the running guest images")
        if command[1] == "info":
            return SimpleNamespace(stdout=json.dumps(self.images[command[-1]]))
        self.assertEqual(command[1], "resize")
        path = command[-2]
        self.events.append(("resize", path))
        if path == self.fail_path:
            raise subprocess.CalledProcessError(1, command, stderr="injected image failure")
        if not self.ignore_growth:
            self.images[path]["virtual-size"] = int(command[-1])
        return SimpleNamespace(stdout="")

    def patch_netbox(self, config, object_id, changes):
        self.events.append("netbox:" + changes["status"])
        self.writes.append(copy.deepcopy(changes))
        self.record["status"] = changes["status"]

    def resize(self, dry_run=False):
        return vmresize.resize_vm(self.vm, self.record, self.config, self.project, dry_run)

    def mutations(self):
        return [command for command in self.commands if command[:2] == ["qemu-img", "resize"]
                or command[0] == "virsh" and command[3] in ("start", "shutdown", "define", "destroy")]

    def test_running_vm_stops_grows_all_disks_and_starts_without_redefining_xml_or_touching_cdrom(self):
        self.assertEqual(self.resize(), 0)
        self.assertEqual(self.state, "running")
        self.assertEqual(self.record["status"], "active")
        self.assertTrue(all(info["virtual-size"] == 16 * MIB for info in self.images.values()))
        self.assertLess(self.events.index("netbox:offline"), self.events.index("shutdown"))
        self.assertLess(self.events.index("shutdown"), self.events.index(("resize", str(self.paths[0]))))
        self.assertLess(self.events.index(("resize", str(self.paths[1]))), self.events.index("start"))
        self.assertEqual(len([c for c in self.mutations() if c[:2] == ["qemu-img", "resize"]]), 2)
        self.assertFalse(any("install.iso" in command for command in self.mutations()))
        self.assertFalse(any("define" in command or "destroy" in command for command in self.commands))
        self.assertFalse(vmresize.resize_journal(self.project, "guest").exists())

    def test_initially_stopped_vm_is_started_after_growth(self):
        self.state = "shut off"
        self.assertEqual(self.resize(), 0)
        self.assertNotIn("shutdown", self.events)
        self.assertIn("start", self.events)

    def test_matching_sizes_are_read_only_and_do_not_restart_or_start_a_stopped_vm(self):
        for state in ("running", "shut off"):
            with self.subTest(state=state):
                self.state = state
                for image in self.images.values():
                    image["virtual-size"] = 16 * MIB
                self.assertEqual(self.resize(), 0)
                self.assertEqual(self.state, state)
                self.assertEqual(self.mutations(), [])
                self.assertEqual(self.writes, [])
                self.assertFalse((self.project / "state").exists())

    def test_dry_run_does_not_stop_resize_write_netbox_or_create_state(self):
        self.assertEqual(self.resize(dry_run=True), 0)
        self.assertEqual(self.state, "running")
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.writes, [])
        self.assertFalse((self.project / "state").exists())
        self.assertIn("WOULD SHUT DOWN", self.output.getvalue())
        self.assertIn("WOULD START", self.output.getvalue())

    def test_smaller_second_disk_rejects_entire_operation_before_shutdown(self):
        self.vm["disks"][1]["size_mb"] = 4
        with self.assertRaisesRegex(ValueError, "shrinking is not supported"):
            self.resize()
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.writes, [])

    def test_uuid_mismatch_and_unwritable_images_fail_before_shutdown(self):
        self.vm["uuid"] = "00000000-0000-4000-8000-000000000002"
        with self.assertRaisesRegex(ValueError, "UUID differs"):
            self.resize()
        self.vm["uuid"] = self.uuid
        with patch("vmresize.os.access", return_value=False):
            with self.assertRaisesRegex(ValueError, "read/write access"):
                self.resize()
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.writes, [])

    def test_netbox_error_prevents_shutdown_and_image_changes(self):
        with patch("vmresize.patch_vm", side_effect=NetBoxError("HTTP 403")):
            with self.assertRaises(NetBoxError):
                self.resize()
        self.assertEqual(self.state, "running")
        self.assertEqual(self.mutations(), [])

    def test_unknown_zero_capacity_is_rejected_before_shutdown(self):
        self.images[str(self.paths[0])]["virtual-size"] = 0
        with self.assertRaisesRegex(ValueError, "positive disk capacity"):
            self.resize()
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.writes, [])

    def test_sharing_a_disk_via_a_hardlink_is_rejected_before_shutdown(self):
        self.other_path = self.project / "shared.qcow2"
        self.other_path.hardlink_to(self.paths[0])
        with self.assertRaisesRegex(ValueError, "also used by VM"):
            self.resize()
        self.assertEqual(self.mutations(), [])

    def test_snapshots_readonly_block_backends_and_pending_disk_changes_fail_before_shutdown(self):
        for flag in ("snapshots", "readonly", "block", "live_mismatch"):
            with self.subTest(flag=flag):
                setattr(self, flag, "snapshot" if flag == "snapshots" else True)
                with self.assertRaises(ValueError):
                    self.resize()
                setattr(self, flag, "" if flag == "snapshots" else False)
                self.assertEqual(self.mutations(), [])
                self.assertEqual(self.writes, [])

    def test_all_offline_images_are_checked_before_any_growth(self):
        self.images[str(self.paths[1])]["backing-filename"] = "/images-ro/base.raw"
        with self.assertRaisesRegex(ValueError, "standalone"):
            self.resize()
        self.assertEqual(self.state, "shut off")
        self.assertEqual([c for c in self.mutations() if c[0] == "qemu-img"], [])
        self.assertNotIn("start", self.events)

    def test_shutdown_timeout_never_forces_power_off_or_resizes(self):
        self.wont_stop = True
        with patch("vmresize.time.monotonic", side_effect=[0, 61]):
            with self.assertRaisesRegex(ValueError, "did not shut down"):
                self.resize()
        self.assertEqual(self.state, "running")
        self.assertFalse(any(c[0] == "qemu-img" or "destroy" in c for c in self.mutations()))

    def test_normal_in_shutdown_transition_is_allowed(self):
        self.shutdown_states = ["in shutdown", "shut off"]
        with patch("vmresize.time.sleep"):
            self.assertEqual(self.resize(), 0)
        self.assertEqual(self.state, "running")

    def test_partial_growth_resumes_without_regrowing_the_first_disk(self):
        self.fail_path = str(self.paths[1])
        with self.assertRaisesRegex(ValueError, "injected image failure"):
            self.resize()
        self.assertEqual(self.state, "shut off")
        journal = vmresize.resize_journal(self.project, "guest")
        self.assertTrue(journal.exists())
        self.assertNotIn("DO_NOT_STORE_THIS", journal.read_text())
        self.fail_path = None
        self.assertEqual(self.resize(), 0)
        first = [c for c in self.mutations() if c[:2] == ["qemu-img", "resize"] and c[-2] == str(self.paths[0])]
        self.assertEqual(len(first), 1)
        self.assertEqual(self.state, "running")
        self.assertFalse(journal.exists())

    def test_failed_start_resumes_even_when_every_image_already_has_target_capacity(self):
        self.fail_start = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.resize()
        self.assertEqual(self.state, "shut off")
        self.fail_start = False
        self.assertEqual(self.resize(), 0)
        self.assertEqual(len([c for c in self.mutations() if c[0] == "qemu-img"]), 2)

    def test_resize_command_that_does_not_grow_the_image_never_starts_vm(self):
        self.ignore_growth = True
        with self.assertRaisesRegex(ValueError, "capacity differs after resize"):
            self.resize()
        self.assertEqual(self.state, "shut off")
        self.assertNotIn("start", self.events)

    def test_crash_after_start_can_finish_without_a_second_shutdown(self):
        self.bad_live_size = True
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.resize()
        self.assertEqual(self.state, "running")
        self.bad_live_size = False
        self.assertEqual(self.resize(), 0)
        self.assertEqual(self.events.count("shutdown"), 1)
        self.assertEqual(self.events.count("start"), 1)

    def test_changing_netbox_target_during_partial_resize_is_rejected(self):
        self.fail_path = str(self.paths[1])
        with self.assertRaises(ValueError):
            self.resize()
        previous = len(self.mutations())
        self.vm["disks"][1]["size_mb"] = 32
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.resize()
        self.assertEqual(len(self.mutations()), previous)

    def test_another_resize_holding_the_lock_prevents_shutdown(self):
        journal = vmresize.resize_journal(self.project, "guest")
        journal.parent.mkdir(parents=True)
        with journal.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "another resize"):
                self.resize()
        self.assertEqual(self.mutations(), [])

    def test_pending_resize_blocks_create_delete_and_sync(self):
        journal = vmresize.resize_journal(self.project, "guest")
        journal.parent.mkdir(parents=True)
        journal.write_text("{}")
        with self.assertRaisesRegex(ValueError, "unfinished disk resize"):
            vmcreate.create_vm(self.vm, self.config, self.project, False)
        with self.assertRaisesRegex(ValueError, "unfinished disk resize"):
            vmdelete.delete_local_vm(self.config, "guest", self.project, False)
        with patch("vmctl.__file__", str(self.project / "vmctl.py")):
            with self.assertRaisesRegex(ValueError, "unfinished disk resize"):
                vmctl.sync_command(self.config, SimpleNamespace(vm="guest"))
        self.assertEqual(self.mutations(), [])

    def test_pending_resize_blocks_cli_power_commands(self):
        journal = vmresize.resize_journal(self.project, "guest")
        journal.parent.mkdir(parents=True)
        journal.write_text("{}")
        for command in ("start", "shutdown", "reboot", "autostart", "autostart-off"):
            args = vmctl.build_parser().parse_args([command, "guest"])
            with self.subTest(command=command), patch("vmctl.__file__", str(self.project / "vmctl.py")), \
                    patch("vmctl.parse_args", return_value=args), patch("vmctl.load_config", return_value=self.config), \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(vmctl.main(), 1)
            self.assertIn("unfinished disk resize", errors.getvalue())
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.writes, [])

    def test_cli_reads_target_sizes_from_netbox_without_sync_or_cloud_init(self):
        args = vmctl.build_parser().parse_args(["--dry-run", "resize", "guest"])
        with patch("vmctl.find_device", return_value=(10, 4)), patch("vmctl.get_vm", return_value=self.record), \
                patch("vmctl.local_names", return_value=["guest"]), patch("vmctl.verify_vm_serial", return_value=self.uuid), \
                patch("vmctl.local_spec_from_netbox", return_value=self.vm), patch("vmctl.resize_vm", return_value=0) as resize, \
                patch("vmctl.sync_command") as sync, patch("vmctl.cloud_init_from_netbox") as cloud:
            self.assertEqual(vmctl.provision_command(self.config, args), 0)
        self.assertEqual(resize.call_args.args[0]["disks"], self.vm["disks"])
        self.assertTrue(resize.call_args.args[-1])
        sync.assert_not_called()
        cloud.assert_not_called()


if __name__ == "__main__":
    unittest.main()
