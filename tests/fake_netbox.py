"""Small stateful NetBox API double for network lifecycle/partial-failure tests."""

import copy
import urllib.parse

from cloudinit import merge_context
from netbox import NetBoxError


def pk(value):
    return value.get("id") if isinstance(value, dict) else value


class FakeNetBox:
    def __init__(self):
        self.tables = {path: {} for path in (
            "dcim/devices", "dcim/interfaces", "dcim/mac-addresses", "virtualization/clusters",
            "virtualization/virtual-machines", "virtualization/interfaces", "virtualization/virtual-disks",
            "vpn/l2vpns", "vpn/l2vpn-terminations", "extras/tags", "extras/config-contexts",
            "ipam/vlans", "ipam/vlan-groups", "ipam/prefixes", "ipam/ip-addresses", "tenancy/contact-assignments", "tenancy/contacts")}
        self.calls = []
        self.fail = None
        self.next_id = 1000
        self.put("dcim/devices", id=10, name="beer", cluster=4, owner={"id": 900}, site={"id": 3})
        self.put("virtualization/clusters", id=4, name="cluster-a", type={"id": 2, "name": "QEMU-KVM"})
        self.put("ipam/vlans", id=30, name="VM segment", vid=4092)
        self.put("dcim/interfaces", id=20, device=10, name="br1", type="bridge", parent=None,
                 bridge=None, mode="access", untagged_vlan=30, tags=[])
        self.put("extras/tags", id=50, name="vmctl-managed", slug="vmctl-managed")
        self.put("ipam/prefixes", id=40, prefix="192.0.2.0/24", vlan=30, vrf=None, status="active")
        self.put("ipam/prefixes", id=41, prefix="2001:db8::/64", vlan=30, vrf=None, status="reserved")
        self.put("virtualization/virtual-machines", id=60, name="guest", device=10, cluster=4,
                 serial="00000000-0000-4000-8000-000000000001", vcpus=2, memory=2048, disk=20480,
                 status="planned", start_on_boot="off", description="Guest",
                 local_context_data={"vmctl": {"version": 5, "source": "cloud_image", "image": "/images-ro/base.img",
                     "storage_directory": "/images", "mounted_media": [], "display": {"type": "none"},
                     "cloud_init": {"root_ssh_authorized_keys": ["ssh-ed25519 AAAA admin"],
                                    "network": {"br1": {"gateway4": "192.0.2.1", "gateway6": None}}}}})
        self.put("virtualization/interfaces", id=70, virtual_machine=60, name="eth0", enabled=True,
                 primary_mac_address=80, mode=None, untagged_vlan=None, description="")
        self.put("dcim/mac-addresses", id=80, mac_address="52:54:00:00:00:01",
                 assigned_object_type="virtualization.vminterface", assigned_object_id=70)
        self.put("virtualization/virtual-disks", id=90, virtual_machine=60, name="guest", size=20480,
                 description="/images/guest.qcow2")
        self.put("ipam/ip-addresses", id=100, address="192.0.2.10/24", assigned_object_type="virtualization.vminterface", assigned_object_id=70)
        self.put("ipam/ip-addresses", id=101, address="2001:db8::10/64", assigned_object_type="virtualization.vminterface", assigned_object_id=70)

    def put(self, table, **record):
        self.tables[table][record["id"]] = copy.deepcopy(record)
        return record

    def get(self, table, object_id):
        return self.request({}, "GET", f"{table}/{object_id}/")

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def _expand(self, table, raw):
        record = copy.deepcopy(raw)
        relations = {"device": "dcim/devices", "cluster": "virtualization/clusters",
                     "virtual_machine": "virtualization/virtual-machines", "vlan": "ipam/vlans",
                     "untagged_vlan": "ipam/vlans", "primary_mac_address": "dcim/mac-addresses",
                     "bridge": "dcim/interfaces", "l2vpn": "vpn/l2vpns"}
        for field, related in relations.items():
            value = record.get(field)
            if value is not None and isinstance(value, int):
                source = self.tables[related].get(value, {"id": value})
                record[field] = {key: copy.deepcopy(source[key]) for key in (
                    "id", "name", "vid", "slug", "type", "mac_address", "description") if key in source}
        if "tags" in record:
            record["tags"] = [copy.deepcopy(self.tables["extras/tags"][pk(tag)]) for tag in record["tags"]]
        if table == "virtualization/virtual-machines":
            record["config_context"] = merge_context(record.get("config_context") or {}, record.get("local_context_data") or {})
        return record

    def _matches(self, table, row, query):
        for field, values in query.items():
            if field in ("limit", "offset"):
                continue
            if field in ("device_id", "virtual_machine_id", "vlan_id", "l2vpn_id"):
                actual = pk(row.get(field.removesuffix("_id")))
            elif field in ("vminterface_id", "interface_id"):
                kind = "virtualization.vminterface" if field == "vminterface_id" else "dcim.interface"
                if row.get("assigned_object_type") != kind:
                    return False
                actual = row.get("assigned_object_id")
            else:
                actual = row.get(field)
            if str(actual).lower() not in {str(value).lower() for value in values}:
                return False
        return True

    def request(self, config, method, path, payload=None):
        self.calls.append((method, path, copy.deepcopy(payload)))
        if self.fail and self.fail(method, path, payload):
            raise NetBoxError("HTTP 503: injected API failure")
        parsed = urllib.parse.urlsplit(path)
        parts = parsed.path.strip("/").split("/")
        object_id = int(parts.pop()) if parts[-1].isdigit() else None
        table = "/".join(parts)
        if table not in self.tables:
            raise AssertionError((method, path, payload))
        rows = self.tables[table]
        if method == "GET":
            if object_id is not None:
                if object_id not in rows:
                    raise NetBoxError("HTTP 404")
                return self._expand(table, rows[object_id])
            query = urllib.parse.parse_qs(parsed.query)
            result = [self._expand(table, row) for row in rows.values() if self._matches(table, row, query)]
            return {"results": result, "next": None, "count": len(result)}
        if method == "POST":
            row = copy.deepcopy(payload)
            if table == "vpn/l2vpn-terminations":
                key = row["assigned_object_type"], row["assigned_object_id"]
                if any((item["assigned_object_type"], item["assigned_object_id"]) == key for item in rows.values()):
                    raise NetBoxError("HTTP 400: termination already assigned")
                if sum(pk(item["l2vpn"]) == pk(row["l2vpn"]) for item in rows.values()) >= 2:
                    raise NetBoxError("HTTP 400: EPL cannot have more than two terminations")
            if table == "vpn/l2vpns" and any(row["name"] == item["name"] or row["slug"] == item["slug"] for item in rows.values()):
                raise NetBoxError("HTTP 400: duplicate L2VPN name/slug")
            if table in ("dcim/interfaces", "virtualization/interfaces"):
                parent = "device" if table.startswith("dcim") else "virtual_machine"
                if any(row["name"] == item["name"] and pk(row[parent]) == pk(item[parent]) for item in rows.values()):
                    raise NetBoxError("HTTP 400: duplicate interface name")
            self.next_id += 1
            row["id"] = self.next_id
            row.setdefault("tags", [])
            rows[row["id"]] = row
            return self._expand(table, row)
        if object_id not in rows:
            raise NetBoxError("HTTP 404")
        if method == "PATCH":
            if table == "virtualization/interfaces" and "name" in payload:
                if any(item["id"] != object_id and item["name"] == payload["name"]
                       and pk(item["virtual_machine"]) == pk(rows[object_id]["virtual_machine"]) for item in rows.values()):
                    raise NetBoxError("HTTP 400: duplicate interface name")
            rows[object_id].update(copy.deepcopy(payload))
            return self._expand(table, rows[object_id])
        if method == "DELETE":
            if table in ("dcim/interfaces", "virtualization/interfaces"):
                kind = "dcim.interface" if table.startswith("dcim") else "virtualization.vminterface"
                self.tables["vpn/l2vpn-terminations"] = {key: value for key, value in self.tables["vpn/l2vpn-terminations"].items()
                    if not (value["assigned_object_type"] == kind and value["assigned_object_id"] == object_id)}
                self.tables["dcim/mac-addresses"] = {key: value for key, value in self.tables["dcim/mac-addresses"].items()
                    if not (value.get("assigned_object_type") == kind and value.get("assigned_object_id") == object_id)}
            if table == "vpn/l2vpns":
                self.tables["vpn/l2vpn-terminations"] = {key: value for key, value in self.tables["vpn/l2vpn-terminations"].items()
                    if pk(value["l2vpn"]) != object_id}
            if table == "virtualization/virtual-machines":
                for nic in list(self.tables["virtualization/interfaces"].values()):
                    if pk(nic["virtual_machine"]) == object_id:
                        self.request(config, "DELETE", f"virtualization/interfaces/{nic['id']}/")
                self.tables["virtualization/virtual-disks"] = {key: value for key, value in self.tables["virtualization/virtual-disks"].items()
                    if pk(value["virtual_machine"]) != object_id}
            del rows[object_id]
            return {}
        raise AssertionError(method)
