"""Version 5 networking: VM NIC <-> EPL <-> host TAP -> bridge -> VLAN/prefixes."""

import copy
import hashlib
import ipaddress
import re
import urllib.parse

from netbox import (COMPONENT_NAME, NetBoxError, _list_results, _request, interface_ips,
                    patch_vm, vm_interfaces)
from vmcreate import host_interface_name


MANAGED_TAG = "vmctl-managed"
NETWORK_VERSION = 5


def object_id(value):
    return value.get("id") if isinstance(value, dict) else value


def choice(value):
    return value.get("value") if isinstance(value, dict) else value


def _list(config: dict, path: str, **filters) -> list[dict]:
    try:
        return _list_results(config, path + "?" + urllib.parse.urlencode({**filters, "limit": 100}, doseq=True))
    except NetBoxError as error:
        raise NetBoxError(f"EPL networking: cannot read {path}: {error}") from error


def _get(config: dict, path: str) -> dict:
    try:
        return _request(config, "GET", path)
    except NetBoxError as error:
        raise NetBoxError(f"EPL networking: cannot read {path}: {error}") from error


def _managed(record: dict) -> bool:
    return any(tag.get("slug") == MANAGED_TAG for tag in record.get("tags", []))


def _tags(record: dict, tag_id: int) -> list[int]:
    return sorted({object_id(tag) for tag in record.get("tags", [])} | {tag_id})


def _tag(config: dict) -> int:
    records = _list(config, "extras/tags/", slug=MANAGED_TAG)
    records = [item for item in records if item.get("slug") == MANAGED_TAG]
    if len(records) != 1:
        raise NetBoxError(f"EPL networking: create the NetBox tag {MANAGED_TAG!r} for interfaces and L2VPNs before provisioning")
    allowed = set(records[0].get("object_types") or [])
    if allowed and not {"dcim.interface", "vpn.l2vpn"}.issubset(allowed):
        raise NetBoxError("EPL networking: vmctl-managed tag must allow dcim.interface and vpn.l2vpn object types")
    return records[0]["id"]


def host_device(config: dict, record: dict) -> dict:
    device_id = object_id(record.get("device"))
    if not device_id:
        raise NetBoxError("EPL networking needs a VM assigned to its host Device")
    return _get(config, f"dcim/devices/{device_id}/")


def bridge_record(config: dict, device_id: int, name: str) -> dict:
    bridges = [item for item in _list(config, "dcim/interfaces/", device_id=device_id, name=name)
               if item.get("name") == name and object_id(item.get("device")) == device_id]
    if len(bridges) != 1:
        raise NetBoxError(f"EPL networking: create bridge {name!r} manually on Device #{device_id} in NetBox")
    bridge = bridges[0]
    if choice(bridge.get("type")) != "bridge":
        raise NetBoxError(f"EPL networking: Device #{device_id}/{name} must have Type=Bridge")
    return bridge


def prefix_pools(config: dict, bridge: dict) -> list[dict]:
    """Address pools are native Prefix -> VLAN links; allocation stays in IPAM."""
    vlan_id = object_id(bridge.get("untagged_vlan"))
    if not vlan_id:
        return []
    prefixes = _list(config, "ipam/prefixes/", vlan_id=vlan_id)
    pools = []
    for item in prefixes:
        if object_id(item.get("vlan")) != vlan_id:
            continue
        prefix = ipaddress.ip_network(item["prefix"])
        status = choice(item.get("status"))
        pools.append({"id": item["id"], "prefix": str(prefix), "family": prefix.version,
                      "vrf": item.get("vrf"), "status": status, "url": item.get("url"),
                      "allocatable": status in ("active", "reserved")})
    return sorted(pools, key=lambda item: (item["family"], ipaddress.ip_network(item["prefix"]).network_address,
                                         ipaddress.ip_network(item["prefix"]).prefixlen, item["id"]))


def _bridge_vlan(config: dict, bridge: dict, record: dict) -> None:
    vlan_id = object_id(bridge.get("untagged_vlan"))
    if not vlan_id:
        return
    vlan = _get(config, f"ipam/vlans/{vlan_id}/")
    group_id = object_id(vlan.get("group"))
    if group_id:
        group = _get(config, f"ipam/vlan-groups/{group_id}/")
        if (group.get("scope_type") == "virtualization.cluster"
                and group.get("scope_id") != object_id(record.get("cluster"))):
            raise NetBoxError("EPL networking: bridge VLAN Group is scoped to another cluster")
        vlan["group"] = group
    bridge["untagged_vlan"] = vlan


def _terms(config: dict, **filters) -> list[dict]:
    return _list(config, "vpn/l2vpn-terminations/", **filters)


def _nic_terms(config: dict, interface_id: int) -> list[dict]:
    return [item for item in _terms(config, vminterface_id=interface_id)
            if item.get("assigned_object_type") == "virtualization.vminterface"
            and item.get("assigned_object_id") == interface_id]


def _validate_tap(tap: dict) -> None:
    if choice(tap.get("type")) == "virtual" and not tap.get("parent") and not tap.get("lag"):
        return

    def reference(value):
        if not value:
            return "empty"
        if isinstance(value, dict):
            label = value.get("name") or value.get("display")
            return f"{label} (ID {value['id']})" if label else f"ID {value['id']}"
        return f"ID {value}"

    raise NetBoxError(
        f"EPL networking: invalid host TAP {tap.get('name')!r} on Device {reference(tap.get('device'))} "
        f"(interface ID {tap['id']}): Type={choice(tap.get('type'))!r}; "
        f"Parent Interface={reference(tap.get('parent'))}; LAG={reference(tap.get('lag'))}; "
        f"Bridged Interface={reference(tap.get('bridge'))}; "
        "expected Type=Virtual with empty Parent Interface and LAG"
    )


def _connection(config: dict, record: dict, nic: dict, *, pools: bool = True) -> dict:
    terms = _nic_terms(config, nic["id"])
    if len(terms) != 1:
        raise NetBoxError(f"EPL networking: VM Interface {nic['name']!r} needs exactly one L2VPN termination; found {len(terms)}")
    link_id = object_id(terms[0].get("l2vpn"))
    link = _get(config, f"vpn/l2vpns/{link_id}/")
    if choice(link.get("type")) != "epl":
        raise NetBoxError(f"EPL networking: {link.get('name', link_id)!r} must have Type=EPL")
    ends = _terms(config, l2vpn_id=link_id)
    guests = [item for item in ends if item.get("assigned_object_type") == "virtualization.vminterface"
              and item.get("assigned_object_id") == nic["id"]]
    taps = [item for item in ends if item.get("assigned_object_type") == "dcim.interface"]
    if len(ends) != 2 or len(guests) != 1 or len(taps) != 1:
        raise NetBoxError(f"EPL networking: {link.get('name', link_id)!r} needs exactly VM Interface #{nic['id']} and one host TAP; check termination read permissions too")
    tap = _get(config, f"dcim/interfaces/{taps[0]['assigned_object_id']}/")
    device_id = object_id(record.get("device"))
    if object_id(tap.get("device")) != device_id:
        raise NetBoxError(f"EPL networking: TAP {tap.get('name')!r} is on another host Device")
    _validate_tap(tap)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", tap.get("name", "")):
        raise NetBoxError("EPL networking: host TAP name must be 1-15 Linux interface characters")
    bridge_id = object_id(tap.get("bridge"))
    if not bridge_id:
        raise NetBoxError(f"EPL networking: TAP {tap['name']!r} needs Bridged Interface")
    bridge = _get(config, f"dcim/interfaces/{bridge_id}/")
    if object_id(bridge.get("device")) != device_id or choice(bridge.get("type")) != "bridge":
        raise NetBoxError("EPL networking: TAP bridge must be Type=Bridge on the same host Device")
    bridge_vlan = object_id(bridge.get("untagged_vlan"))
    if bridge_vlan:
        _bridge_vlan(config, bridge, record)
    for component in (nic, tap):
        vlan_id = object_id(component.get("untagged_vlan"))
        if vlan_id and vlan_id != bridge_vlan:
            raise NetBoxError(f"EPL networking: {component['name']!r} VLAN differs from its bridge")
    return {"link": link, "tap": tap, "bridge": bridge,
            "prefixes": prefix_pools(config, bridge) if pools else []}


def resolve_interface(config: dict, record: dict, nic: dict) -> dict:
    connection = _connection(config, record, nic)
    tap, bridge, link = (connection[key] for key in ("tap", "bridge", "link"))
    return {"name": nic["name"], "host_dev": tap["name"], "bridge": bridge["name"],
            "netbox_interface_id": nic["id"], "host_interface_id": tap["id"],
            "l2vpn": {"id": link["id"], "name": link["name"]},
            "vlan": bridge.get("untagged_vlan"), "prefixes": connection["prefixes"]}


def show_network(config: dict, record: dict) -> None:
    """Inspect links/pools before deployment or assigning guest IP addresses."""
    print(f"NetBox network: {record['name']}")
    interfaces = vm_interfaces(config, record["id"])
    if not interfaces:
        print("  No VM Interfaces; prepare the VM or add an interface first")
    for nic in interfaces:
        connection = _connection(config, record, nic, pools=False)
        _describe(config, record, nic, connection)
        mac = (nic.get("primary_mac_address") or {}).get("mac_address")
        print(f"    Guest MAC: {mac or 'not assigned'}")
        addresses = interface_ips(config, nic["id"])
        print("    Assigned IP: " + (", ".join(item["address"] for item in addresses) or "none; select addresses from the listed prefixes in IPAM"))


def _slug(device_id: int, interface_id: int) -> str:
    return f"vmctl-{device_id}-nic-{interface_id}"


def _link_name(host: dict, record: dict, nic: dict) -> str:
    name = f"{host['name']}-{record['name']}-{nic['name']}"
    digest = hashlib.sha256(f"{host['id']}:{nic['id']}".encode()).hexdigest()[:10]
    return f"{name[:88]}-{digest}"


def _stable_tap(value) -> bool:
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", value) is not None
            and re.fullmatch(r"vnet\d+", value) is None)


def preflight(config: dict, record: dict, bridges: list[str]) -> dict:
    host = host_device(config, record)
    if not object_id(host.get("owner")):
        raise NetBoxError("EPL networking: host Device needs an Owner for host-scoped L2VPN permissions")
    tag = _tag(config)
    known = {name: bridge_record(config, host["id"], name) for name in dict.fromkeys(bridges)}
    for bridge in known.values():
        vlan_id = object_id(bridge.get("untagged_vlan"))
        if vlan_id:
            _bridge_vlan(config, bridge, {**record, "cluster": record.get("cluster") or host.get("cluster")})
            vlan = bridge["untagged_vlan"]
            if record.get("id") and object_id(vlan.get("site")) not in (None, object_id(record.get("site"))):
                raise NetBoxError("EPL networking: VLAN site differs from VM site; set the VM site before binding its VLAN")
    return {"host": host, "tag": tag, "bridges": known}


def _describe(config: dict, record: dict, nic: dict, connection: dict) -> None:
    tap, bridge, link = (connection[key] for key in ("tap", "bridge", "link"))
    print(f"  LINK {record['name']}/{nic['name']} -> EPL {link['name']} -> "
          f"Device #{object_id(record['device'])}/{tap['name']} -> {bridge['name']}")
    vlan = bridge.get("untagged_vlan")
    if vlan:
        vlan = vlan if isinstance(vlan, dict) else {"id": vlan}
        group = vlan.get("group") or {}
        print(f"    VLAN: {vlan.get('vid', '?')} {vlan.get('name', '')} (ID {vlan['id']})"
              + (f"; group {group.get('name', group.get('id'))}" if group else ""))
        pools = prefix_pools(config, bridge)
        for pool in pools:
            vrf = pool.get("vrf") or {}
            print(f"    IPv{pool['family']} prefix: {pool['prefix']} (VRF {vrf.get('name', 'global')}, {pool['status']})")
        if not pools:
            print("    Prefixes: no visible prefixes assigned to this VLAN")
    else:
        print("    Prefixes: assign the bridge an untagged VLAN and associate IPv4/IPv6 prefixes with that VLAN in IPAM")


def ensure_link(config: dict, record: dict, nic: dict, bridge_name: str, *, host_dev: str | None = None,
                dry_run: bool = False, update: bool = False, adopt: bool = False,
                checked: dict | None = None) -> dict:
    """Idempotent NetBox-only connection writer; bridge records are never created."""
    checked = checked or preflight(config, record, [bridge_name])
    host, tag = checked["host"], checked["tag"]
    bridge = checked["bridges"][bridge_name]
    device_id = host["id"]
    terms = _nic_terms(config, nic["id"])
    if len(terms) > 1:
        raise NetBoxError("EPL networking: ambiguous VM Interface terminations")
    links = _list(config, "vpn/l2vpns/", slug=_slug(device_id, nic["id"]))
    if terms:
        link = _get(config, f"vpn/l2vpns/{object_id(terms[0]['l2vpn'])}/")
        if links and links[0]["id"] != link["id"]:
            raise NetBoxError("EPL networking: NIC is connected to a different L2VPN")
    elif len(links) <= 1:
        link = links[0] if links else None
    else:
        raise NetBoxError("EPL networking: ambiguous managed L2VPN slug")
    if link:
        owner_id = object_id(link.get("owner"))
        if (choice(link.get("type")) != "epl"
                or owner_id != object_id(host["owner"]) and not (adopt and owner_id is None)):
            raise NetBoxError("EPL networking: existing L2VPN has conflicting type or Owner")
        if not _managed(link) and not adopt:
            raise NetBoxError("EPL networking: existing L2VPN is not vmctl-managed; use adopt to take it into management")
        ends = _terms(config, l2vpn_id=link["id"])
        for end in ends:
            if end["assigned_object_type"] == "virtualization.vminterface" and end["assigned_object_id"] != nic["id"]:
                raise NetBoxError("EPL networking: existing L2VPN belongs to another guest interface")
            if end["assigned_object_type"] not in ("dcim.interface", "virtualization.vminterface"):
                raise NetBoxError("EPL networking: unsupported L2VPN peer type")
        peers = [end for end in ends if end["assigned_object_type"] == "dcim.interface"]
        if len(peers) > 1 or len(ends) > 2:
            raise NetBoxError("EPL networking: conflicting L2VPN terminations")
    else:
        ends, peers = [], []
    if peers:
        tap = _get(config, f"dcim/interfaces/{peers[0]['assigned_object_id']}/")
        if object_id(tap.get("device")) != device_id:
            raise NetBoxError("EPL networking: existing TAP belongs to another host")
        if host_dev and tap["name"] != host_dev:
            raise NetBoxError("EPL networking: observed TAP differs from the existing EPL peer")
        host_dev = tap["name"]
        if not update:
            bridge = _get(config, f"dcim/interfaces/{object_id(tap.get('bridge'))}/")
            if object_id(bridge.get("device")) != device_id or choice(bridge.get("type")) != "bridge":
                raise NetBoxError("EPL networking: existing TAP has no valid local bridge")
    else:
        host_dev = host_dev or host_interface_name(record["name"], f"nic-{nic['id']}")
        candidates = [item for item in _list(config, "dcim/interfaces/", device_id=device_id, name=host_dev)
                      if item.get("name") == host_dev and object_id(item.get("device")) == device_id]
        if len(candidates) > 1:
            raise NetBoxError("EPL networking: duplicate host TAP records")
        tap = candidates[0] if candidates else None
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", host_dev or ""):
        raise NetBoxError("EPL networking: TAP name must be 1-15 Linux interface characters")
    if tap:
        _validate_tap(tap)
        if not _managed(tap) and not adopt:
            raise NetBoxError("EPL networking: host TAP name is occupied by an unmanaged interface")
        tap_terms = _terms(config, interface_id=tap["id"])
        if any(not link or object_id(item["l2vpn"]) != link["id"] for item in tap_terms):
            raise NetBoxError("EPL networking: host TAP already belongs to another L2VPN")
        if object_id(tap.get("bridge")) != bridge["id"] and not update:
            raise NetBoxError("EPL networking: existing TAP is assigned to another bridge")
    vlan_id = object_id(bridge.get("untagged_vlan"))
    _bridge_vlan(config, bridge, record)
    if any(choice(item.get("mode")) not in (None, "", "access") for item in (nic, tap or {})):
        raise NetBoxError("EPL networking: tagged/trunk NIC or TAP requires manual review; access VLAN automation will not overwrite it")
    if not vlan_id and any(object_id(item.get("untagged_vlan")) for item in (nic, tap or {})):
        raise NetBoxError("EPL networking: bridge has no untagged VLAN but a NIC/TAP does; configure the bridge VLAN first")
    vlan_fields = {"mode": "access" if vlan_id else "", "untagged_vlan": vlan_id}
    tap_update = tap is not None and (
        object_id(tap.get("bridge")) != bridge["id"] or not _managed(tap)
        or (choice(tap.get("mode")) or "") != vlan_fields["mode"]
        or object_id(tap.get("untagged_vlan")) != vlan_id)
    link_update = link is not None and (
        not _managed(link) or object_id(link.get("owner")) != object_id(host["owner"]))
    nic_update = ((choice(nic.get("mode")) or "") != vlan_fields["mode"]
                  or object_id(nic.get("untagged_vlan")) != vlan_id)
    changed = (tap is None or link is None or tap_update or link_update or nic_update
               or any(not any(end["assigned_object_type"] == kind and end["assigned_object_id"] == pk for end in ends)
                      for kind, pk in (("virtualization.vminterface", nic["id"]), ("dcim.interface", tap["id"]))))
    if dry_run:
        print(f"  WOULD ENSURE {record['name']}/{nic['name']} <-> EPL {_slug(device_id, nic['id'])} "
              f"<-> {host['name']}/{host_dev} -> {bridge['name']}")
        connection = {"link": link or {"name": _link_name(host, record, nic)},
                      "tap": tap or {"name": host_dev}, "bridge": bridge, "changed": changed}
        _describe(config, record, nic, connection)
        return connection
    if tap is None:
        tap = _request(config, "POST", "dcim/interfaces/", {
            "device": device_id, "name": host_dev, "type": "virtual", "parent": None,
            "bridge": bridge["id"], "enabled": True, "tags": [tag], **vlan_fields,
            "description": "Local KVM TAP managed by vmctl"})
    elif tap_update:
        changes = {"bridge": bridge["id"], "tags": _tags(tap, tag), **vlan_fields}
        tap = _request(config, "PATCH", f"dcim/interfaces/{tap['id']}/", changes)
    if link is None:
        link = _request(config, "POST", "vpn/l2vpns/", {
            "name": _link_name(host, record, nic), "slug": _slug(device_id, nic["id"]), "type": "epl",
            "owner": object_id(host["owner"]), "tags": [tag],
            "description": "Local KVM Ethernet connection through TAP"})
    elif link_update:
        link = _request(config, "PATCH", f"vpn/l2vpns/{link['id']}/", {
            "tags": _tags(link, tag), "owner": object_id(host["owner"])})
    for object_type, object_pk in (("virtualization.vminterface", nic["id"]), ("dcim.interface", tap["id"])):
        if not any(end["assigned_object_type"] == object_type and end["assigned_object_id"] == object_pk for end in ends):
            _request(config, "POST", "vpn/l2vpn-terminations/", {
                "l2vpn": link["id"], "assigned_object_type": object_type, "assigned_object_id": object_pk})
    if nic_update:
        _request(config, "PATCH", f"virtualization/interfaces/{nic['id']}/", vlan_fields)
    connection = _connection(config, record, {**nic, **vlan_fields}, pools=False)
    connection["changed"] = changed
    _describe(config, record, nic, connection)
    return connection


def delete_link(config: dict, record: dict, nic: dict, dry_run: bool) -> None:
    """Delete TAP first, then EPL: its guest termination keeps retry reachability."""
    host = host_device(config, record)
    terms = _nic_terms(config, nic["id"])
    if len(terms) > 1:
        raise NetBoxError("EPL networking: ambiguous links during removal")
    if terms:
        link = _get(config, f"vpn/l2vpns/{object_id(terms[0]['l2vpn'])}/")
    else:
        links = _list(config, "vpn/l2vpns/", slug=_slug(host["id"], nic["id"]))
        if len(links) > 1:
            raise NetBoxError("EPL networking: ambiguous partial L2VPN during removal")
        link = links[0] if links else None
    if link is None:
        tap = _partial_tap(config, record, nic, host)
        if tap:
            _delete_tap(config, host, tap, None, dry_run)
        return
    if not _managed(link) or choice(link.get("type")) != "epl" or object_id(link.get("owner")) != object_id(host.get("owner")):
        raise NetBoxError("EPL networking: refusing to delete an unmanaged or foreign L2VPN")
    ends = _terms(config, l2vpn_id=link["id"])
    peers = []
    for end in ends:
        if end["assigned_object_type"] == "virtualization.vminterface" and end["assigned_object_id"] == nic["id"]:
            continue
        if end["assigned_object_type"] != "dcim.interface":
            raise NetBoxError("EPL networking: L2VPN has a foreign termination")
        peers.append(end)
    if len(peers) > 1 or len(ends) > 2:
        raise NetBoxError("EPL networking: inconsistent L2VPN during removal")
    if peers:
        tap = _get(config, f"dcim/interfaces/{peers[0]['assigned_object_id']}/")
        _delete_tap(config, host, tap, link["id"], dry_run)
    else:
        tap = _partial_tap(config, record, nic, host)
        if tap:
            _delete_tap(config, host, tap, link["id"], dry_run)
    if dry_run:
        print(f"WOULD DELETE EPL {link['name']} (bridge remains)")
    else:
        _request(config, "DELETE", f"vpn/l2vpns/{link['id']}/")


def _partial_tap(config: dict, record: dict, nic: dict, host: dict) -> dict | None:
    context = (record.get("local_context_data") or {}).get("vmctl") or {}
    journal = context.get("network_migration") or {}
    saved = next((item for item in journal.get("targets", []) if item["interface_id"] == nic["id"]), {})
    name = saved.get("host_dev") or host_interface_name(record["name"], f"nic-{nic['id']}")
    candidates = [item for item in _list(config, "dcim/interfaces/", device_id=host["id"], name=name)
                  if item.get("name") == name and object_id(item.get("device")) == host["id"] and _managed(item)]
    if len(candidates) > 1:
        raise NetBoxError("EPL networking: ambiguous partial TAP during removal")
    return candidates[0] if candidates else None


def _delete_tap(config: dict, host: dict, tap: dict, link_id: int | None, dry_run: bool) -> None:
    if (not _managed(tap) or choice(tap.get("type")) != "virtual"
            or object_id(tap.get("device")) != host["id"] or tap.get("parent") or tap.get("lag")):
        raise NetBoxError("EPL networking: refusing to delete an unmanaged or foreign TAP")
    if any(object_id(item["l2vpn"]) != link_id for item in _terms(config, interface_id=tap["id"])):
        raise NetBoxError("EPL networking: TAP belongs to another L2VPN")
    if (tap.get("count_ipaddresses", 0) or _list(config, "ipam/ip-addresses/",
            assigned_object_type="dcim.interface", assigned_object_id=tap["id"])):
        raise NetBoxError("EPL networking: host TAP has IP addresses; remove them before deleting it")
    if dry_run:
        print(f"WOULD DELETE NetBox TAP {host['name']}/{tap['name']}")
    else:
        _request(config, "DELETE", f"dcim/interfaces/{tap['id']}/")


def migrate_interfaces(config: dict, record: dict, observed: list[dict], dry_run: bool,
                       rename: bool = False) -> bool:
    """Migrate topology in NetBox, preserving interface IDs, IPs, MACs and TAPs."""
    interfaces = vm_interfaces(config, record["id"])
    if len(interfaces) != len(observed):
        raise NetBoxError("EPL networking: interface counts differ; run full adopt first")
    data = copy.deepcopy(record.get("local_context_data") or {})
    context = data.setdefault("vmctl", {})
    if not isinstance(context, dict) or context.get("version") not in (2, 3, 4, 5):
        raise NetBoxError("EPL networking: full adopt is needed before interface-only migration")
    layout = context.get("interfaces") or {}
    if not isinstance(layout, dict):
        raise NetBoxError("EPL networking: invalid legacy vmctl.interfaces mapping")
    journal = context.get("network_migration")
    if journal is not None:
        if (not isinstance(journal, dict) or not isinstance(journal.get("targets"), list)
                or any(not isinstance(item, dict) or type(item.get("interface_id")) is not int
                       or any(not isinstance(item.get(key), str) for key in ("old_name", "name", "host_dev", "mac", "bridge"))
                       for item in journal["targets"])):
            raise NetBoxError("EPL networking: invalid vmctl.network_migration journal")
    saved = {item["interface_id"]: item for item in journal.get("targets", [])} if isinstance(journal, dict) else {}
    if journal and (len(saved) != len(journal["targets"]) or set(saved) != {item["id"] for item in interfaces}):
        raise NetBoxError("EPL networking: NIC set changed during migration; inspect vmctl.network_migration")
    plan, used = [], set()
    old_names = {}
    for index, local in enumerate(observed):
        matches = [nic for nic in interfaces if nic["id"] not in used
                   and (nic.get("primary_mac_address") or {}).get("mac_address", "").lower()
                   == (local.get("mac_address") or "").lower()]
        if len(matches) != 1:
            raise NetBoxError(f"EPL networking: cannot uniquely match local MAC {local.get('mac_address')}; set Primary MAC first")
        nic = matches[0]
        used.add(nic["id"])
        old_name = saved.get(nic["id"], {}).get("old_name", nic["name"])
        old_names[nic["id"]] = old_name
        name = saved.get(nic["id"], {}).get("name") or (f"eth{index}" if rename else nic["name"])
        if not COMPONENT_NAME.fullmatch(name):
            raise NetBoxError("EPL networking: invalid target VM Interface name")
        previous = layout.get(old_name) or {}
        if not isinstance(previous, dict):
            raise NetBoxError("EPL networking: invalid legacy interface mapping entry")
        observed_dev = local.get("host_dev")
        if _stable_tap(observed_dev):
            host_dev = observed_dev
        elif previous.get("host_dev"):
            host_dev = previous["host_dev"]
        elif context.get("version") == NETWORK_VERSION and not saved and _nic_terms(config, nic["id"]):
            host_dev = _connection(config, record, nic, pools=False)["tap"]["name"]
        else:
            host_dev = host_interface_name(record["name"], f"nic-{nic['id']}")
        if saved:
            if (saved[nic["id"]]["mac"].lower() != local["mac_address"].lower()
                    or saved[nic["id"]]["bridge"] != local["bridge"]
                    or _stable_tap(observed_dev) and saved[nic["id"]]["host_dev"] != observed_dev):
                raise NetBoxError("EPL networking: observed NIC changed during migration")
            host_dev = saved[nic["id"]]["host_dev"]
        plan.append((nic, name, host_dev, local["bridge"]))
    targets = [name for _, name, _, _ in plan]
    if len(set(targets)) != len(targets) or len({tap for _, _, tap, _ in plan}) != len(plan):
        raise NetBoxError("EPL networking: duplicate migration NIC or TAP names")
    checked = preflight(config, record, [bridge for _, _, _, bridge in plan])
    # Renaming must not silently lose settings keyed by the old NIC name.
    local_cloud = context.get("cloud_init") or {}
    rendered_context = (record.get("config_context") or {}).get("vmctl") or {}
    rendered_cloud = rendered_context.get("cloud_init") or {}
    if not isinstance(local_cloud, dict) or not isinstance(rendered_cloud, dict):
        raise NetBoxError("EPL networking: cloud_init must be a mapping before migration")
    local_network = local_cloud.get("network") or {}
    rendered_network = rendered_cloud.get("network") or {}
    if not isinstance(local_network, dict) or not isinstance(rendered_network, dict):
        raise NetBoxError("EPL networking: cloud_init.network must be a mapping before migration")
    host_networks = []
    for field in ("config_context", "local_context_data"):
        host_context = (checked["host"].get(field) or {}).get("vmctl") or {}
        host_cloud = host_context.get("cloud_init") or {}
        if not isinstance(host_cloud, dict) or not isinstance(host_cloud.get("network") or {}, dict):
            raise NetBoxError("EPL networking: Device cloud_init.network must be a mapping before migration")
        host_networks.append(host_cloud.get("network") or {})
    renames = {old_names[nic["id"]]: name for nic, name, _, _ in plan if old_names[nic["id"]] != name}
    original_network = dict(local_network)
    for old, new in renames.items():
        if ((old in rendered_network and rendered_network[old] != local_network.get(old))
                or any(old in network for network in host_networks)):
            raise NetBoxError(f"EPL networking: shared Config Context or Device Context uses network.{old}; move it to a bridge key or {new} before renaming")
        if old in original_network and new in original_network and new not in renames:
            if original_network[old] != original_network[new]:
                raise NetBoxError(f"EPL networking: conflicting cloud_init.network keys {old} and {new}")
    if renames and local_network:
        changed_network = {key: value for key, value in original_network.items() if key not in renames}
        changed_network.update({new: original_network[old] for old, new in renames.items() if old in original_network})
        context["cloud_init"]["network"] = changed_network
    network_changed = False
    for nic, name, host_dev, bridge in plan:
        connection = ensure_link(config, record, {**nic, "name": name}, bridge, host_dev=host_dev,
                                 dry_run=True, update=True, adopt=True, checked=checked)
        network_changed = network_changed or connection["changed"] or nic["name"] != name
        network_changed = network_changed or bool(re.fullmatch(
            r"Host interface: [A-Za-z0-9_.-]{1,15}; bridge: [A-Za-z0-9_.-]+", str(nic.get("description") or "")))
        if nic["name"] != name:
            print(f"  WOULD RENAME VM Interface #{nic['id']}: {nic['name']} -> {name} (MAC/IP retained)")
    if dry_run:
        print(f"WOULD MIGRATE {record['name']} network to EPL schema v{NETWORK_VERSION}")
        return True
    context["version"] = NETWORK_VERSION
    for field in ("interfaces", "interface_bridges", "interface_name", "bridge", "network_migration"):
        context.pop(field, None)
    schema_changed = data != (record.get("local_context_data") or {}) or network_changed
    if not journal and schema_changed:
        pending_data = copy.deepcopy(record.get("local_context_data") or {})
        pending_data.setdefault("vmctl", {})["network_migration"] = {"targets": [
            {"interface_id": nic["id"], "old_name": old_names[nic["id"]], "name": name,
             "mac": (nic.get("primary_mac_address") or {})["mac_address"],
             "host_dev": host_dev, "bridge": bridge}
            for nic, name, host_dev, bridge in plan]}
        patch_vm(config, record["id"], {"local_context_data": pending_data,
                                      "changelog_message": "vmctl started resumable EPL network migration"})
    # Temporary names avoid unique-name collisions (including eth0 <-> eth1).
    for nic, name, _, _ in plan:
        if nic["name"] != name:
            _request(config, "PATCH", f"virtualization/interfaces/{nic['id']}/", {"name": f"vmctl-tmp-{nic['id']}"})
    for nic, name, host_dev, bridge in plan:
        if nic["name"] != name:
            _request(config, "PATCH", f"virtualization/interfaces/{nic['id']}/", {"name": name})
        connection = ensure_link(config, record, {**nic, "name": name}, bridge, host_dev=host_dev,
                                 update=True, adopt=True, checked=checked)
        schema_changed = bool(connection["changed"]) or schema_changed
        if re.fullmatch(r"Host interface: [A-Za-z0-9_.-]{1,15}; bridge: [A-Za-z0-9_.-]+", str(nic.get("description") or "")):
            _request(config, "PATCH", f"virtualization/interfaces/{nic['id']}/", {
                "description": "Local KVM guest interface connected through EPL"})
            schema_changed = True
    if schema_changed or journal:
        patch_vm(config, record["id"], {"local_context_data": data,
                                      "changelog_message": "vmctl migrated networking to TAP/EPL objects"})
    print(f"{'Migrated' if schema_changed else 'UNCHANGED'} {record['name']} networking to EPL; libvirt and IPAM assignments unchanged")
    return schema_changed
