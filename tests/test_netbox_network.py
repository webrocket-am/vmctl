import contextlib
import copy
import io
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import netbox
import netbox_network as network
from creation_report import print_creation_summary
import vmcreate
import vmctl
from fake_netbox import FakeNetBox


class EPLNetworkTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeNetBox()
        self.config = {"netbox": {"device": "beer", "key": "test-token"},
                       "network": {"bridge": "br1"}, "storage": {"directory": "/images"},
                       "host": {"libvirt_uri": "qemu:///system"}}
        for name in ("netbox._request", "netbox_network._request", "vmctl._request", "cloudinit._request"):
            patcher = patch(name, side_effect=self.api.request)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stdout = io.StringIO()
        output = contextlib.redirect_stdout(self.stdout)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def record(self):
        return self.api.get("virtualization/virtual-machines", 60)

    def nic(self, object_id=70):
        return self.api.get("virtualization/interfaces", object_id)

    def ensure(self, **kwargs):
        return network.ensure_link(self.config, self.record(), self.nic(), "br1", **kwargs)

    def taps(self):
        return [row for row in self.api.tables["dcim/interfaces"].values() if row["type"] == "virtual"]

    def unassign_ips(self):
        for row in self.api.tables["ipam/ip-addresses"].values():
            row["assigned_object_type"] = None
            row["assigned_object_id"] = None

    def test_complete_graph_is_the_only_v5_network_source_and_exposes_both_prefix_families(self):
        with patch("vmctl.subprocess.run") as local:
            connection = self.ensure()
            spec = netbox.local_spec_from_netbox(self.record(), self.config)
        local.assert_not_called()
        nic = spec["interfaces"][0]
        self.assertEqual(nic["name"], "eth0")
        self.assertEqual(nic["bridge"], "br1")
        self.assertEqual(nic["host_dev"], connection["tap"]["name"])
        self.assertEqual(nic["mac_address"], "52:54:00:00:00:01")
        self.assertEqual(nic["addresses"], ["192.0.2.10/24", "2001:db8::10/64"])
        self.assertEqual([item["prefix"] for item in nic["prefixes"]], ["192.0.2.0/24", "2001:db8::/64"])
        self.assertEqual(nic["vlan"]["id"], 30)
        self.assertEqual(self.nic()["untagged_vlan"]["id"], 30)
        self.assertIsNone(connection["tap"].get("parent"))
        self.assertEqual(len(self.api.tables["vpn/l2vpn-terminations"]), 2)
        self.assertFalse(network._terms(self.config, interface_id=20))
        self.assertNotIn("interfaces", self.record()["local_context_data"]["vmctl"])

    def test_repeated_ensure_is_idempotent(self):
        self.ensure()
        snapshot = copy.deepcopy(self.api.tables)
        self.api.calls.clear()
        self.assertFalse(self.ensure()["changed"])
        self.assertEqual(self.api.tables, snapshot)
        self.assertEqual(self.api.writes(), [])

    def test_dry_run_has_no_netbox_or_local_side_effects(self):
        snapshot = copy.deepcopy(self.api.tables)
        with patch("vmctl.subprocess.run") as local:
            self.ensure(dry_run=True)
        local.assert_not_called()
        self.assertEqual(self.api.tables, snapshot)
        self.assertEqual(self.api.writes(), [])
        self.assertIn("IPv4 prefix: 192.0.2.0/24", self.stdout.getvalue())
        self.assertIn("IPv6 prefix: 2001:db8::/64", self.stdout.getvalue())

    def test_bridge_and_management_tag_are_manual_prerequisites(self):
        for table, object_id in (("dcim/interfaces", 20), ("extras/tags", 50)):
            with self.subTest(table=table):
                self.api.__init__()
                del self.api.tables[table][object_id]
                with self.assertRaises(netbox.NetBoxError):
                    self.ensure()
                self.assertEqual(self.api.writes(), [])
        self.api.__init__()
        self.api.tables["extras/tags"][50]["object_types"] = ["dcim.interface"]
        with self.assertRaisesRegex(netbox.NetBoxError, "tag must allow"):
            self.ensure()
        self.assertEqual(self.api.writes(), [])

    def test_partial_connection_creation_can_be_retried_without_duplicates(self):
        for phase in ("link", "guest", "tap"):
            with self.subTest(phase=phase):
                self.api.__init__()
                self.api.fail = lambda method, path, payload: method == "POST" and (
                    phase == "link" and path == "vpn/l2vpns/" or
                    path == "vpn/l2vpn-terminations/" and payload["assigned_object_type"] == (
                        "virtualization.vminterface" if phase == "guest" else "dcim.interface"))
                with self.assertRaises(netbox.NetBoxError):
                    self.ensure()
                self.api.fail = None
                self.ensure()
                self.assertEqual(len(self.taps()), 1)
                self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 1)
                self.assertEqual(len(self.api.tables["vpn/l2vpn-terminations"]), 2)

    def test_partial_connection_can_be_removed_without_orphans(self):
        for phase in ("link", "termination"):
            with self.subTest(phase=phase):
                self.api.__init__()
                self.api.fail = lambda method, path, payload: method == "POST" and path == (
                    "vpn/l2vpns/" if phase == "link" else "vpn/l2vpn-terminations/")
                with self.assertRaises(netbox.NetBoxError):
                    self.ensure()
                self.api.fail = None
                network.delete_link(self.config, self.record(), self.nic(), False)
                self.assertEqual(self.taps(), [])
                self.assertEqual(self.api.tables["vpn/l2vpns"], {})
                self.assertEqual(self.api.tables["vpn/l2vpn-terminations"], {})
                self.assertIn(20, self.api.tables["dcim/interfaces"])

    def test_removal_retries_after_tap_was_deleted_and_preserves_shared_segment(self):
        self.ensure()
        self.api.fail = lambda method, path, payload: method == "DELETE" and path.startswith("vpn/l2vpns/")
        with self.assertRaises(netbox.NetBoxError):
            network.delete_link(self.config, self.record(), self.nic(), False)
        self.assertEqual(len(self.api.tables["vpn/l2vpn-terminations"]), 1)
        self.assertEqual(self.taps(), [])
        self.api.fail = None
        network.delete_link(self.config, self.record(), self.nic(), False)
        for table, object_id in (("dcim/interfaces", 20), ("ipam/vlans", 30), ("ipam/prefixes", 40), ("ipam/prefixes", 41)):
            self.assertIn(object_id, self.api.tables[table])
        self.assertEqual(self.api.tables["vpn/l2vpns"], {})

    def test_foreign_host_or_bridge_is_rejected_by_reader(self):
        self.ensure()
        for object_id in (self.taps()[0]["id"], 20):
            with self.subTest(object_id=object_id):
                row = self.api.tables["dcim/interfaces"][object_id]
                row["device"] = 11
                with self.assertRaises(netbox.NetBoxError):
                    network.resolve_interface(self.config, self.record(), self.nic())
                row["device"] = 10

    def test_invalid_epl_type_and_termination_count_are_rejected(self):
        self.ensure()
        link = next(iter(self.api.tables["vpn/l2vpns"].values()))
        link["type"] = "vxlan"
        with self.assertRaisesRegex(netbox.NetBoxError, "Type=EPL"):
            network.resolve_interface(self.config, self.record(), self.nic())
        link["type"] = "epl"
        self.api.put("vpn/l2vpn-terminations", id=999, l2vpn=link["id"],
                     assigned_object_type="virtualization.vminterface", assigned_object_id=999)
        with self.assertRaisesRegex(netbox.NetBoxError, "exactly VM Interface"):
            network.resolve_interface(self.config, self.record(), self.nic())

    def test_unmanaged_links_and_tap_ip_addresses_prevent_automatic_cleanup(self):
        self.ensure()
        link = next(iter(self.api.tables["vpn/l2vpns"].values()))
        link["tags"] = []
        self.api.calls.clear()
        with self.assertRaisesRegex(netbox.NetBoxError, "unmanaged"):
            network.delete_link(self.config, self.record(), self.nic(), False)
        self.assertEqual(self.api.writes(), [])
        link["tags"] = [50]
        tap = self.taps()[0]
        tap["count_ipaddresses"] = 1
        with self.assertRaisesRegex(netbox.NetBoxError, "has IP addresses"):
            network.delete_link(self.config, self.record(), self.nic(), False)
        self.assertIn(tap["id"], self.api.tables["dcim/interfaces"])

    def test_multiple_nics_share_one_bridge_but_have_distinct_taps_and_epls(self):
        self.ensure()
        self.api.put("virtualization/interfaces", id=71, virtual_machine=60, name="backup", primary_mac_address=81)
        self.api.put("dcim/mac-addresses", id=81, mac_address="52:54:00:00:00:02")
        network.ensure_link(self.config, self.record(), self.nic(71), "br1")
        self.assertEqual(len(self.taps()), 2)
        self.assertEqual(len({row["name"] for row in self.taps()}), 2)
        self.assertEqual({row["bridge"] for row in self.taps()}, {20})
        self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 2)
        self.assertEqual(len(self.api.tables["vpn/l2vpn-terminations"]), 4)
        self.assertEqual(len(self.api.tables["ipam/ip-addresses"]), 2)  # No automatic allocation.

    def test_missing_vlan_is_allowed_without_querying_prefixes(self):
        self.api.tables["dcim/interfaces"][20]["untagged_vlan"] = None
        self.ensure()
        resolved = network.resolve_interface(self.config, self.record(), self.nic())
        self.assertEqual(resolved["prefixes"], [])
        self.assertFalse(any(path.startswith("ipam/prefixes/") for _, path, _ in self.api.calls))

    def test_access_vlan_setup_does_not_overwrite_a_manually_configured_trunk(self):
        nic = self.api.tables["virtualization/interfaces"][70]
        nic.update(mode="tagged", tagged_vlans=[30, 31])
        with self.assertRaisesRegex(netbox.NetBoxError, "will not overwrite"):
            self.ensure()
        self.assertEqual(nic["tagged_vlans"], [30, 31])
        self.assertEqual(self.api.writes(), [])

    def legacy_setup(self):
        name = "vm-guest-old"
        raw = self.api.tables["virtualization/virtual-machines"][60]
        context = raw["local_context_data"]["vmctl"]
        context.update(version=4, interfaces={name: {"host_dev": name, "bridge": "br1"}})
        context["cloud_init"]["network"][name] = {"dns_servers": ["192.0.2.54"]}
        context["cloud_init"]["root_password"] = "ROOT_SECRET"
        self.api.tables["virtualization/interfaces"][70].update(name=name, description="Administrator note")
        return [{"name": "inet", "host_dev": name, "bridge": "br1", "mac_address": "52:54:00:00:00:01"}]

    def test_migration_identifies_invalid_existing_tap_and_can_continue_after_manual_correction(self):
        for invalid in ({"type": {"value": "1000base-t", "label": "1000BASE-T"}},
                        {"parent": {"id": 20, "name": "br1"}},
                        {"lag": {"id": 22, "name": "bond0"}}):
            with self.subTest(invalid=invalid):
                self.api.__init__()
                observed = self.legacy_setup()
                self.api.put("dcim/interfaces", id=21, device=10, name="vm-guest-old", type="virtual",
                             parent=None, lag=None, bridge=None, tags=[])
                self.api.tables["dcim/interfaces"][21].update(invalid)
                snapshot = copy.deepcopy(self.api.tables)
                self.api.calls.clear()
                with self.assertRaises(netbox.NetBoxError) as raised:
                    network.migrate_interfaces(self.config, self.record(), observed, False, True)
                detail = str(raised.exception)
                self.assertIn("invalid host TAP 'vm-guest-old'", detail)
                self.assertIn("Device beer (ID 10)", detail)
                self.assertIn("interface ID 21", detail)
                self.assertIn("Type=", detail)
                self.assertIn("Parent Interface=", detail)
                self.assertIn("LAG=", detail)
                self.assertIn("Bridged Interface=empty", detail)
                for field in ("parent", "lag"):
                    if field in invalid:
                        self.assertIn(invalid[field]["name"], detail)
                hint = vmctl.error_hint(raised.exception, "adopt", "guest")
                self.assertIn("Bridged Interface", hint)
                self.assertIn("Parent Interface и LAG — пустые", hint)
                self.assertNotIn("--interfaces-only", hint)
                self.assertEqual(self.api.tables, snapshot)
                self.assertEqual(self.api.writes(), [])
                self.api.tables["dcim/interfaces"][21].update(type="virtual", parent=None, lag=None, bridge=20)
                self.api.calls.clear()
                network.migrate_interfaces(self.config, self.record(), observed, False, True)
                self.assertEqual(self.nic()["name"], "eth0")
                self.assertEqual(network.resolve_interface(self.config, self.record(), self.nic())["host_interface_id"], 21)
                self.assertEqual(self.api.tables["ipam/ip-addresses"], snapshot["ipam/ip-addresses"])
                self.assertFalse(any(method == "POST" and path == "dcim/interfaces/" for method, path, _ in self.api.writes()))

    def test_migration_renames_without_recreating_nics_or_touching_ipam_or_libvirt(self):
        observed = self.legacy_setup()
        addresses = copy.deepcopy(self.api.tables["ipam/ip-addresses"])
        with patch("vmctl.subprocess.run") as local:
            self.assertTrue(network.migrate_interfaces(self.config, self.record(), observed, False, True))
        local.assert_not_called()
        self.assertEqual(self.nic()["name"], "eth0")
        self.assertEqual(self.nic()["description"], "Administrator note")
        self.assertEqual(self.nic()["primary_mac_address"]["id"], 80)
        self.assertEqual(self.api.tables["ipam/ip-addresses"], addresses)
        context = self.record()["local_context_data"]["vmctl"]
        self.assertEqual(context["version"], 5)
        self.assertNotIn("interfaces", context)
        self.assertNotIn("network_migration", context)
        self.assertEqual(context["cloud_init"]["network"]["eth0"]["dns_servers"], ["192.0.2.54"])
        self.assertEqual(self.taps()[0]["name"], "vm-guest-old")
        self.assertNotIn("ROOT_SECRET", self.stdout.getvalue())
        self.api.calls.clear()
        self.assertFalse(network.migrate_interfaces(self.config, self.record(), observed, False, True))
        self.assertEqual(self.api.writes(), [])

    def test_migration_can_resume_after_renaming_or_partial_link_creation(self):
        for phase in ("rename", "termination"):
            with self.subTest(phase=phase):
                self.api.__init__()
                observed = self.legacy_setup()
                self.api.fail = lambda method, path, payload: (
                    phase == "rename" and method == "PATCH" and path == "virtualization/interfaces/70/" and payload.get("name") == "eth0"
                    or phase == "termination" and method == "POST" and path == "vpn/l2vpn-terminations/"
                    and payload["assigned_object_type"] == "dcim.interface")
                with self.assertRaises(netbox.NetBoxError):
                    network.migrate_interfaces(self.config, self.record(), observed, False, True)
                self.assertIn("network_migration", self.record()["local_context_data"]["vmctl"])
                self.api.fail = None
                network.migrate_interfaces(self.config, self.record(), observed, False, True)
                self.assertEqual(self.nic()["name"], "eth0")
                self.assertEqual(self.record()["local_context_data"]["vmctl"]["version"], 5)
                self.assertEqual(len(self.taps()), 1)
                self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 1)
                self.assertEqual(self.record()["local_context_data"]["vmctl"]["cloud_init"]["network"]["eth0"]["dns_servers"], ["192.0.2.54"])

    def test_renaming_requires_shared_context_keys_to_be_moved_explicitly(self):
        observed = self.legacy_setup()
        raw = self.api.tables["virtualization/virtual-machines"][60]
        del raw["local_context_data"]["vmctl"]["cloud_init"]["network"]["vm-guest-old"]
        raw["config_context"] = {"vmctl": {"cloud_init": {"network": {"vm-guest-old": {"gateway4": "192.0.2.1"}}}}}
        self.api.calls.clear()
        with self.assertRaisesRegex(netbox.NetBoxError, "shared Config Context"):
            network.migrate_interfaces(self.config, self.record(), observed, False, True)
        self.assertEqual(self.api.writes(), [])

    def test_rename_does_not_drop_inherited_network_fields_or_device_settings(self):
        for source in ("VM", "Device rendered", "Device local"):
            with self.subTest(source=source):
                self.api.__init__()
                observed = self.legacy_setup()
                data = {"vmctl": {"cloud_init": {"network": {"vm-guest-old": {"gateway4": "192.0.2.1"}}}}}
                if source == "VM":
                    self.api.tables["virtualization/virtual-machines"][60]["config_context"] = data
                else:
                    field = "config_context" if source == "Device rendered" else "local_context_data"
                    self.api.tables["dcim/devices"][10][field] = data
                self.api.calls.clear()
                with self.assertRaisesRegex(netbox.NetBoxError, "Context uses network"):
                    network.migrate_interfaces(self.config, self.record(), observed, False, True)
                self.assertEqual(self.api.writes(), [])

    def test_prepare_creates_graph_in_netbox_and_lists_prefixes_without_allocating_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = Path(directory) / "guest.toml"
            spec.write_text('[vm]\nname="newguest"\nsource="cloud_image"\nimage="/images-ro/base.img"\n'
                            'vcpus=2\nmemory_mb=2048\ndisk_gb=20\n')
            with patch("vmctl.subprocess.run") as local, patch("vmctl.create_vm") as create:
                self.assertEqual(vmctl.provision_command(self.config, Namespace(
                    command="prepare", spec=spec, dry_run=False)), 0)
            local.assert_not_called()
            create.assert_not_called()
        record = next(row for row in self.api.tables["virtualization/virtual-machines"].values() if row["name"] == "newguest")
        self.assertEqual(record["local_context_data"]["vmctl"]["version"], 5)
        self.assertNotIn("interfaces", record["local_context_data"]["vmctl"])
        self.assertEqual(len(self.taps()), 1)
        self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 1)
        self.assertEqual(len(self.api.tables["ipam/ip-addresses"]), 2)
        self.assertIn("IPv4 prefix: 192.0.2.0/24", self.stdout.getvalue())

    def test_create_reads_existing_graph_and_only_stages_the_vm_after_local_creation(self):
        self.ensure()
        self.api.calls.clear()
        with patch("vmctl.local_names", return_value=[]), patch("vmctl.create_vm", return_value=0) as create:
            self.assertEqual(vmctl.provision_command(self.config, Namespace(
                command="create", target="guest", dry_run=False)), 0)
        spec = create.call_args.args[0]
        self.assertEqual(spec["interfaces"][0]["prefixes"][0]["prefix"], "192.0.2.0/24")
        self.assertEqual(json.loads(spec["cloud_init_data"]["network-config"])["ethernets"]["nic0"]["routes"], [
            {"to": "0.0.0.0/0", "via": "192.0.2.1"}])
        self.assertEqual([(method, path) for method, path, _ in self.api.writes()], [
            ("PATCH", "virtualization/virtual-machines/60/")])
        self.assertEqual(self.record()["status"], "staged")
        print_creation_summary(spec, True)
        self.assertIn("Топология NetBox и адресные пулы", self.stdout.getvalue())
        self.assertIn("IPv4 prefix: 192.0.2.0/24", self.stdout.getvalue())
        self.assertNotIn("ssh-ed25519 AAAA admin", self.stdout.getvalue())

    def test_create_does_not_invent_missing_network_objects(self):
        with patch("vmctl.local_names", return_value=[]), patch("vmctl.create_vm") as create, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(vmctl.provision_command(self.config, Namespace(
                command="create", target="guest", dry_run=True)), 1)
        create.assert_not_called()
        self.assertEqual(self.api.writes(), [])
        self.assertIn("needs exactly one L2VPN termination", errors.getvalue())

    def test_delete_netbox_removes_managed_network_but_keeps_bridge_vlan_prefixes_and_ip_objects(self):
        self.ensure()
        self.unassign_ips()
        with patch("vmctl.subprocess.run") as local:
            self.assertEqual(vmctl.delete_vm(self.config, Namespace(action="netbox", vm="guest", dry_run=False)), 0)
        local.assert_not_called()
        self.assertEqual(self.taps(), [])
        self.assertEqual(self.api.tables["vpn/l2vpns"], {})
        self.assertEqual(self.api.tables["virtualization/interfaces"], {})
        self.assertEqual(self.api.tables["dcim/mac-addresses"], {})
        self.assertIn(20, self.api.tables["dcim/interfaces"])
        self.assertEqual(set(self.api.tables["ipam/ip-addresses"]), {100, 101})
        self.assertEqual(set(self.api.tables["ipam/prefixes"]), {40, 41})

    def test_nic_add_and_remove_manage_the_whole_connection(self):
        self.ensure()
        with patch("vmctl._stopped", return_value=False), patch("vmctl.subprocess.run") as local:
            self.assertEqual(vmctl.component_command(self.config, Namespace(
                command="nic", action="add", vm="guest", name="backup", bridge=None, mac=None, dry_run=False)), 0)
            self.assertEqual({item["name"] for item in self.api.tables["virtualization/interfaces"].values()}, {"eth0", "backup"})
            self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 2)
            self.assertEqual(vmctl.component_command(self.config, Namespace(
                command="nic", action="remove", vm="guest", name="backup", dry_run=False)), 0)
        local.assert_not_called()
        self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 1)
        self.assertEqual(len(self.taps()), 1)
        self.assertNotIn("interfaces", self.record()["local_context_data"]["vmctl"])

    def test_network_command_works_before_ip_assignment_and_without_libvirt(self):
        self.ensure()
        self.unassign_ips()
        self.api.calls.clear()
        with patch("vmctl.subprocess.run") as local:
            network.show_network(self.config, self.record())
        local.assert_not_called()
        self.assertEqual(self.api.writes(), [])
        self.assertIn("Assigned IP: none", self.stdout.getvalue())
        self.assertIn("IPv4 prefix: 192.0.2.0/24", self.stdout.getvalue())
        self.assertIn("IPv6 prefix: 2001:db8::/64", self.stdout.getvalue())

    def test_site_scoped_vlan_is_validated_before_connection_writes(self):
        self.api.tables["ipam/vlans"][30]["site"] = {"id": 3}
        with self.assertRaisesRegex(netbox.NetBoxError, "VLAN site differs"):
            self.ensure()
        self.assertEqual(self.api.writes(), [])
        self.api.tables["virtualization/virtual-machines"][60]["site"] = {"id": 3}
        self.ensure()
        self.assertEqual(self.nic()["untagged_vlan"]["id"], 30)

    def test_v5_sync_reads_connections_without_preparing_or_generating_cloud_init(self):
        self.ensure()
        self.api.tables["virtualization/virtual-machines"][60]["status"] = "staged"
        self.api.calls.clear()
        with patch("vmctl.local_names", return_value=["guest"]), \
                patch("vmctl.local_uuid", return_value=self.record()["serial"]), \
                patch("vmctl.verify_local_vm"), patch("vmctl.create_vm") as create, \
                patch("vmctl.cloud_init_from_netbox") as cloud, \
                patch("vmctl.subprocess.run", side_effect=lambda command, **kwargs: SimpleNamespace(
                    stdout="Autostart: disable\n" if "dominfo" in command else "shut off")):
            self.assertEqual(vmctl.provision_command(self.config, Namespace(
                command="sync", vm="guest", dry_run=False, purge=False)), 0)
        create.assert_not_called()
        cloud.assert_not_called()
        self.assertEqual(self.api.writes(), [])

    def test_pending_migration_blocks_sync_before_assigning_missing_primary_macs(self):
        self.api.tables["virtualization/virtual-machines"][60]["local_context_data"]["vmctl"]["network_migration"] = {"targets": []}
        self.api.tables["virtualization/interfaces"][70]["primary_mac_address"] = None
        snapshot = copy.deepcopy(self.api.tables)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), patch("vmctl.local_names", return_value=["guest"]), \
                    patch("vmctl.local_uuid", return_value=self.record()["serial"]), \
                    patch("vmctl.redefine_vm") as redefine, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(vmctl.provision_command(self.config, Namespace(
                    command="sync", vm="guest", dry_run=dry_run, purge=False)), 1)
            redefine.assert_not_called()
            self.assertEqual(self.api.tables, snapshot)
            self.assertEqual(self.api.writes(), [])
            self.assertIn("migration is pending", errors.getvalue())

    def test_audit_shows_network_pools_and_detects_wrong_tap_with_matching_mac_and_bridge(self):
        self.ensure()
        spec = netbox.local_spec_from_netbox(self.record(), self.config)
        local = {"uuid": self.record()["serial"], "vcpus": 2, "memory_mb": 2048,
                 "disk_mb": 20480, "status": "offline", "autostart": False,
                 "description": "Guest", "display": {"type": "none"},
                 "disk_paths": ["/images/guest.qcow2"], "mounted_media": spec["mounted_media"],
                 "disks": [{"path": "/images/guest.qcow2", "size_bytes": 20480 * 1024**2}]}
        self.api.calls.clear()
        for wrong_tap in (False, True):
            with self.subTest(wrong_tap=wrong_tap):
                nic = dict(spec["interfaces"][0])
                if wrong_tap:
                    nic["host_dev"] = "tap-wrong"
                self.stdout.seek(0)
                self.stdout.truncate()
                with patch("vmctl.local_names", return_value=["guest"]), \
                        patch("vmctl.inspect_vm", return_value={**local, "interfaces": [nic]}):
                    self.assertEqual(vmctl.audit(self.config), int(wrong_tap))
                report = self.stdout.getvalue()
                self.assertIn("guest/eth0 -> EPL", report)
                self.assertIn("beer/" + spec["interfaces"][0]["host_dev"] + " -> br1", report)
                self.assertIn("IPv4 prefix: 192.0.2.0/24", report)
                self.assertIn("IPv6 prefix: 2001:db8::/64", report)
                self.assertEqual("DIFF guest interfaces:" in report, wrong_tap)
        self.assertEqual(self.api.writes(), [])

    def test_renaming_multiple_interfaces_does_not_require_new_libvirt_aliases(self):
        self.ensure()
        self.api.put("virtualization/interfaces", id=71, virtual_machine=60, name="old-backup", primary_mac_address=81)
        self.api.put("dcim/mac-addresses", id=81, mac_address="52:54:00:00:00:02")
        self.api.put("ipam/ip-addresses", id=102, address="192.0.2.11/24", assigned_object_type="virtualization.vminterface", assigned_object_id=71)
        network.ensure_link(self.config, self.record(), self.nic(71), "br1")
        old = netbox.local_spec_from_netbox(self.record(), self.config)
        xml = vmcreate.domain_xml(old, Path("/images/guest.qcow2"), "br1", Path("/images/guest-seed.iso"))
        observed = [{"host_dev": item["host_dev"], "bridge": item["bridge"], "mac_address": item["mac_address"]}
                    for item in old["interfaces"]]
        network.migrate_interfaces(self.config, self.record(), observed, False, True)
        new = netbox.local_spec_from_netbox(self.record(), self.config)
        self.assertEqual([item["name"] for item in new["interfaces"]], ["eth0", "eth1"])
        with patch("vmcreate.subprocess.run", return_value=SimpleNamespace(stdout=xml)):
            vmcreate.verify_local_vm(new, self.config)

    def test_full_adopt_of_a_new_local_guest_finishes_with_v5_network(self):
        vm = {"name": "imported", "uuid": "00000000-0000-4000-8000-000000000002", "vcpus": 2,
              "memory_mb": 2048, "disk_mb": 20480, "status": "offline", "autostart": False,
              "disks": [{"path": "/images/imported.qcow2", "size_mb": 20480, "target": "vda"}],
              "mounted_media": [], "display": {"type": "none"},
              "interfaces": [{"name": "inet", "mac_address": "52:54:00:00:00:02",
                              "host_dev": "vm-imp-123456", "bridge": "br1"}]}
        with patch("vmctl.local_names", return_value=["imported"]), patch("vmctl.inspect_vm", return_value=vm), \
                patch("vmctl.subprocess.run") as local:
            self.assertEqual(vmctl.adopt(self.config, False, "imported"), 0)
        local.assert_not_called()
        imported = next(item for item in self.api.tables["virtualization/virtual-machines"].values() if item["name"] == "imported")
        self.assertEqual(imported["local_context_data"]["vmctl"]["version"], 5)
        self.assertNotIn("interfaces", imported["local_context_data"]["vmctl"])
        self.assertEqual(self.taps()[0]["name"], "vm-imp-123456")

    def test_full_adopt_dry_run_can_plan_a_missing_primary_mac(self):
        self.api.tables["virtualization/interfaces"][70]["primary_mac_address"] = None
        vm = {"name": "guest", "uuid": self.record()["serial"], "vcpus": 2, "memory_mb": 2048,
              "disk_mb": 20480, "status": "offline", "autostart": False,
              "disks": [{"path": "/images/guest.qcow2", "size_mb": 20480, "target": "vda"}],
              "mounted_media": [], "display": {"type": "none"},
              "interfaces": [{"name": "inet", "mac_address": "52:54:00:00:00:01",
                              "host_dev": "vm-guest-old", "bridge": "br1"}]}
        with patch("vmctl.local_names", return_value=["guest"]), patch("vmctl.inspect_vm", return_value=vm):
            self.assertEqual(vmctl.adopt(self.config, True, "guest"), 0)
        self.assertEqual(self.api.writes(), [])
        self.assertIn("after the planned VM Interface/MAC reconciliation", self.stdout.getvalue())

    def test_full_adopt_can_add_a_nic_to_v5_when_libvirt_target_is_dynamic(self):
        self.ensure()
        vm = {"name": "guest", "uuid": self.record()["serial"], "vcpus": 2, "memory_mb": 2048,
              "disk_mb": 20480, "status": "offline", "autostart": False,
              "disks": [{"path": "/images/guest.qcow2", "size_mb": 20480, "target": "vda"}],
              "mounted_media": [], "display": {"type": "none"},
              "interfaces": [{"mac_address": "52:54:00:00:00:01", "host_dev": "vnet8", "bridge": "br1"},
                             {"mac_address": "52:54:00:00:00:02", "host_dev": "vnet9", "bridge": "br1"}]}
        with patch("vmctl.local_names", return_value=["guest"]), patch("vmctl.inspect_vm", return_value=vm):
            self.assertEqual(vmctl.adopt(self.config, False, "guest"), 0)
        spec = netbox.local_spec_from_netbox(self.record(), self.config)
        self.assertEqual(len(spec["interfaces"]), 2)
        self.assertEqual(len(self.taps()), 2)
        self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 2)

    def test_full_v5_adopt_resumes_partial_new_connection_with_dynamic_targets(self):
        self.ensure()
        first_tap = self.taps()[0]["name"]
        vm = {"name": "guest", "uuid": self.record()["serial"], "vcpus": 2, "memory_mb": 2048,
              "disk_mb": 20480, "status": "offline", "autostart": False,
              "disks": [{"path": "/images/guest.qcow2", "size_mb": 20480, "target": "vda"}],
              "mounted_media": [], "display": {"type": "none"},
              "interfaces": [{"mac_address": "52:54:00:00:00:01", "host_dev": "vnet8", "bridge": "br1"},
                             {"mac_address": "52:54:00:00:00:02", "host_dev": "vnet9", "bridge": "br1"}]}
        with patch("vmctl.local_names", return_value=["guest"]), patch("vmctl.inspect_vm", return_value=vm):
            self.api.fail = lambda method, path, payload: (method == "POST" and path == "vpn/l2vpn-terminations/"
                                                         and payload["assigned_object_type"] == "dcim.interface")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(vmctl.adopt(self.config, False, "guest"), 1)
            self.assertIn("network_migration", self.record()["local_context_data"]["vmctl"])
            self.api.fail = None
            self.assertEqual(vmctl.adopt(self.config, False, "guest"), 0)
        spec = netbox.local_spec_from_netbox(self.record(), self.config)
        self.assertEqual(spec["interfaces"][0]["host_dev"], first_tap)
        self.assertEqual(len(self.taps()), 2)
        self.assertEqual(len(self.api.tables["vpn/l2vpns"]), 2)
        self.assertEqual(len(self.api.tables["vpn/l2vpn-terminations"]), 4)
        self.assertNotIn("network_migration", self.record()["local_context_data"]["vmctl"])

    def test_prefixes_are_selected_by_vlan_object_not_reused_vid(self):
        self.api.put("ipam/vlans", id=31, name="Other cluster segment", vid=4092)
        self.api.put("ipam/prefixes", id=42, prefix="198.51.100.0/24", vlan=31, status="active", vrf=None)
        self.ensure()
        spec = netbox.local_spec_from_netbox(self.record(), self.config)
        self.assertEqual({item["id"] for item in spec["interfaces"][0]["prefixes"]}, {40, 41})

    def test_vlan_group_can_be_scoped_to_the_specific_cluster(self):
        self.api.put("ipam/vlan-groups", id=35, name="cluster-a networks", scope_type="virtualization.cluster", scope_id=4)
        self.api.tables["ipam/vlans"][30]["group"] = 35
        self.ensure()
        nic = network.resolve_interface(self.config, self.record(), self.nic())
        self.assertEqual(nic["vlan"]["group"]["scope_id"], 4)
        self.assertEqual({item["id"] for item in nic["prefixes"]}, {40, 41})

    def test_vlan_group_of_another_cluster_blocks_connection_creation(self):
        self.api.put("ipam/vlan-groups", id=35, name="cluster-b networks", scope_type="virtualization.cluster", scope_id=5)
        self.api.tables["ipam/vlans"][30]["group"] = 35
        with self.assertRaisesRegex(netbox.NetBoxError, "another cluster"):
            self.ensure()
        self.assertEqual(self.api.writes(), [])

    def test_migration_preserves_custom_fixed_tap_names(self):
        observed = self.legacy_setup()
        observed[0]["host_dev"] = "tap-fixed0"
        network.migrate_interfaces(self.config, self.record(), observed, False, True)
        self.assertEqual(self.taps()[0]["name"], "tap-fixed0")

    def test_interfaces_only_adopt_uses_persistent_nic_order_without_reading_disk_capacity(self):
        self.legacy_setup()
        self.api.put("virtualization/interfaces", id=71, virtual_machine=60, name="backup", primary_mac_address=81)
        self.api.put("dcim/mac-addresses", id=81, mac_address="52:54:00:00:00:02")
        xml = f"""<domain><uuid>{self.record()['serial']}</uuid>
          <memory unit="MiB">2048</memory><vcpu>2</vcpu><devices>
          <disk type="file" device="disk"><source file="/unavailable/guest.qcow2"/><target dev="vda"/></disk>
          <interface type="bridge"><source bridge="br1"/><mac address="52:54:00:00:00:02"/>
            <target dev="tap-backup"/><alias name="ua-old-backup"/></interface>
          <interface type="bridge"><source bridge="br1"/><mac address="52:54:00:00:00:01"/>
            <target dev="vm-guest-old"/><alias name="ua-old-main"/></interface>
          </devices></domain>"""
        addresses = copy.deepcopy(self.api.tables["ipam/ip-addresses"])
        macs = copy.deepcopy(self.api.tables["dcim/mac-addresses"])
        with patch("vmctl.local_names", return_value=["guest"]), \
                patch("inventory._virsh", return_value=xml) as virsh, \
                patch("vmctl.inspect_vm") as full_inventory, patch("vmctl.subprocess.run") as local:
            self.assertEqual(vmctl.adopt(self.config, True, "guest", True, True), 0)
            self.assertEqual(self.api.writes(), [])
            self.assertEqual(vmctl.adopt(self.config, False, "guest", True, True), 0)
        self.assertEqual(virsh.call_args_list, [
            call(self.config, "dumpxml", "--inactive", "--security-info", "guest")
        ] * 2)
        full_inventory.assert_not_called()
        local.assert_not_called()
        self.assertEqual(self.nic(71)["name"], "eth0")
        self.assertEqual(self.nic(70)["name"], "eth1")
        self.assertEqual({row["name"] for row in self.taps()}, {"tap-backup", "vm-guest-old"})
        self.assertEqual(self.api.tables["ipam/ip-addresses"], addresses)
        self.assertEqual(self.api.tables["dcim/mac-addresses"], macs)
        context = self.record()["local_context_data"]["vmctl"]
        self.assertEqual(context["version"], 5)
        self.assertEqual(context["cloud_init"]["network"]["eth1"]["dns_servers"], ["192.0.2.54"])

    def test_v5_migration_preserves_epl_tap_when_persistent_target_is_missing_or_dynamic(self):
        for target in (None, "vnet12"):
            with self.subTest(target=target):
                self.api.__init__()
                self.ensure(host_dev="tap-custom0")
                snapshot = copy.deepcopy(self.api.tables)
                self.api.calls.clear()
                observed = [{"host_dev": target, "bridge": "br1", "mac_address": "52:54:00:00:00:01"}]
                self.assertFalse(network.migrate_interfaces(self.config, self.record(), observed, False, True))
                self.assertEqual(self.api.tables, snapshot)
                self.assertEqual(self.api.writes(), [])

    def test_only_exact_generated_interface_descriptions_are_replaced(self):
        for suffix in ("", "; administrator note"):
            with self.subTest(suffix=suffix):
                self.api.__init__()
                observed = self.legacy_setup()
                description = "Host interface: vm-guest-old; bridge: br1" + suffix
                self.api.tables["virtualization/interfaces"][70]["description"] = description
                network.migrate_interfaces(self.config, self.record(), observed, False, True)
                self.assertEqual(self.nic()["description"], description if suffix else
                                 "Local KVM guest interface connected through EPL")

    def test_migration_can_swap_existing_eth_names_without_changing_ids_or_ips(self):
        self.ensure()
        self.api.put("virtualization/interfaces", id=71, virtual_machine=60, name="eth1", primary_mac_address=81)
        self.api.put("dcim/mac-addresses", id=81, mac_address="52:54:00:00:00:02")
        network.ensure_link(self.config, self.record(), self.nic(71), "br1")
        spec = netbox.local_spec_from_netbox(self.record(), self.config)
        observed = [{key: item[key] for key in ("host_dev", "bridge", "mac_address")}
                    for item in reversed(spec["interfaces"])]
        addresses = copy.deepcopy(self.api.tables["ipam/ip-addresses"])
        network.migrate_interfaces(self.config, self.record(), observed, False, True)
        self.assertEqual(self.nic(70)["name"], "eth1")
        self.assertEqual(self.nic(71)["name"], "eth0")
        self.assertEqual(self.api.tables["ipam/ip-addresses"], addresses)

    def test_v5_rename_is_journaled_even_without_legacy_context_or_nic_specific_cloud_init(self):
        self.ensure()
        self.api.put("virtualization/interfaces", id=71, virtual_machine=60, name="eth1", primary_mac_address=81)
        self.api.put("dcim/mac-addresses", id=81, mac_address="52:54:00:00:00:02")
        network.ensure_link(self.config, self.record(), self.nic(71), "br1")
        spec = netbox.local_spec_from_netbox(self.record(), self.config)
        observed = [{key: item[key] for key in ("host_dev", "bridge", "mac_address")}
                    for item in reversed(spec["interfaces"])]
        self.api.fail = lambda method, path, payload: (method == "PATCH" and path == "virtualization/interfaces/71/"
                                                     and payload.get("name") == "eth0")
        with self.assertRaises(netbox.NetBoxError):
            network.migrate_interfaces(self.config, self.record(), observed, False, True)
        self.assertIn("network_migration", self.record()["local_context_data"]["vmctl"])
        with self.assertRaisesRegex(netbox.NetBoxError, "migration is pending"):
            netbox.local_spec_from_netbox(self.record(), self.config)
        self.api.fail = None
        network.migrate_interfaces(self.config, self.record(), observed, False, True)
        self.assertEqual(self.nic(70)["name"], "eth1")
        self.assertEqual(self.nic(71)["name"], "eth0")
        self.assertNotIn("network_migration", self.record()["local_context_data"]["vmctl"])
        self.api.calls.clear()
        self.assertFalse(network.migrate_interfaces(self.config, self.record(), observed, False, True))
        self.assertEqual(self.api.writes(), [])

    def test_prepare_prefix_read_failure_happens_before_creating_vm(self):
        self.api.fail = lambda method, path, payload: method == "GET" and path.startswith("ipam/prefixes/")
        with tempfile.TemporaryDirectory() as directory:
            spec = Path(directory) / "guest.toml"
            spec.write_text('[vm]\nname="newguest"\nsource="cloud_image"\nimage="/images-ro/base.img"\n'
                            'vcpus=2\nmemory_mb=2048\ndisk_gb=20\n')
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(vmctl.provision_command(self.config, Namespace(
                    command="prepare", spec=spec, dry_run=False)), 1)
        self.assertEqual(self.api.writes(), [])

    def test_creation_error_for_missing_primary_mac_does_not_need_a_local_domain(self):
        self.api.tables["virtualization/interfaces"][70]["primary_mac_address"] = None
        with patch("vmctl.local_names", return_value=[]), patch("vmctl.create_vm") as create, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(vmctl.provision_command(self.config, Namespace(
                command="create", target="guest", dry_run=True)), 1)
        create.assert_not_called()
        self.assertEqual(self.api.writes(), [])
        self.assertIn("Primary MAC гостевому VM Interface", errors.getvalue())
        self.assertNotIn("virsh dumpxml", errors.getvalue())
