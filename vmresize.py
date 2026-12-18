"""Offline, grow-only resizing of registered VM disk images."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET

from inventory import local_names
from netbox import patch_vm, vm_serial_uuid
from vmcreate import NAME_RE, _image_info, _live_disk_info
from vmdelete import _save_journal


def resize_journal(project: Path, name: str) -> Path:
    return project / "state" / "resize" / f"{name}.json"


def require_no_resize(project: Path, name: str) -> None:
    path = resize_journal(project, name)
    if path.exists() or path.is_symlink():
        raise ValueError(f"unfinished disk resize; finish vmctl resize {name} before other changes")


def _virsh(config: dict, *args: str) -> str:
    return subprocess.run(["virsh", "-c", config["host"]["libvirt_uri"], *args],
                          check=True, capture_output=True, text=True,
                          env={**os.environ, "LC_ALL": "C"}).stdout.strip()


def _definition(config: dict, name: str, inactive: bool = True) -> ET.Element:
    return ET.fromstring(_virsh(config, "dumpxml", *(["--inactive"] if inactive else []), name))


def _disks(root: ET.Element) -> dict[str, dict]:
    disks = {}
    for node in root.findall("./devices/disk[@device='disk']"):
        source, target, driver = node.find("source"), node.find("target"), node.find("driver")
        if (node.get("type") != "file" or source is None or not source.get("file")
                or target is None or not target.get("dev") or driver is None
                or driver.get("type") not in ("qcow2", "raw")):
            raise ValueError("resize supports file-backed qcow2/raw disks; block volumes and network storage require a separate backend")
        if node.find("readonly") is not None or node.find("shareable") is not None:
            raise ValueError("resize cannot change readonly or shareable disks")
        if node.find(".//backingStore/source") is not None:
            raise ValueError("resize does not support backing chains or external snapshots")
        path = source.get("file")
        if path in disks:
            raise ValueError("resize found duplicate disk paths")
        disks[path] = {"target": target.get("dev"), "format": driver.get("type"), "node": node}
    return disks


def _identity(path: Path) -> list[int]:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError(f"resize needs an existing regular image file, not a symlink: {path}")
    if not os.access(path, os.R_OK | os.W_OK):
        raise ValueError(f"resize requires read/write access to image: {path}")
    info = path.stat()
    return [info.st_dev, info.st_ino]


def _shared_disks(config: dict, name: str, identities: list[list[int]]) -> None:
    for other in local_names(config):
        if other == name:
            continue
        for inactive in (True, False):
            for node in _definition(config, other, inactive).findall("./devices/disk//source"):
                value = node.get("file") or node.get("dev")
                if not value:
                    continue
                try:
                    info = Path(value).stat()
                except FileNotFoundError:
                    continue
                if [info.st_dev, info.st_ino] in identities:
                    raise ValueError(f"resize disk is also used by VM {other!r}: {value}")


def _offline_info(item: dict) -> int:
    path = Path(item["path"])
    if _identity(path) != item["identity"]:
        raise ValueError(f"resize image was replaced: {path}")
    info = _image_info(path)
    specific = (info.get("format-specific") or {}).get("data") or {}
    if (info.get("format") != item["format"] or info.get("backing-filename")
            or info.get("full-backing-filename") or info.get("snapshots")
            or info.get("encrypted") or specific.get("encrypt")):
        raise ValueError(f"resize needs a standalone, unencrypted {item['format']} image without snapshots: {path}")
    size = info.get("virtual-size")
    if type(size) is not int or size <= 0:
        raise ValueError(f"resize cannot read image capacity: {path}")
    return size


def _check_size(item: dict, actual: int) -> None:
    if actual > item["size_bytes"]:
        raise ValueError(f"disk shrinking is not supported: {item['path']}: "
                         f"actual {actual} bytes, NetBox {item['size_bytes']} bytes")


def _plan(vm: dict, config: dict) -> tuple[str, list[dict]]:
    name = vm["name"]
    state = _virsh(config, "domstate", name)
    if state not in ("running", "shut off"):
        raise ValueError(f"resize cannot operate from power state {state!r}")
    root = _definition(config, name)
    if root.findtext("uuid") != vm["uuid"]:
        raise ValueError("resize: persistent libvirt UUID differs from NetBox Serial")
    disks = _disks(root)
    if state == "running":
        live_root = _definition(config, name, False)
        if live_root.findtext("uuid") != vm["uuid"]:
            raise ValueError("resize: live libvirt UUID differs from NetBox Serial")
        live = _disks(live_root)
        if {p: (r["target"], r["format"]) for p, r in live.items()} != {
                p: (r["target"], r["format"]) for p, r in disks.items()}:
            raise ValueError("resize requires identical live and persistent disk attachments; reconcile disks first")
    wanted = vm.get("disks") or []
    if (not wanted or len({item["path"] for item in wanted}) != len(wanted)
            or {item["path"] for item in wanted} != set(disks)):
        raise ValueError("resize requires NetBox disks to match the attached disks exactly; add/remove disks separately")
    if _virsh(config, "snapshot-list", name, "--name"):
        raise ValueError("resize does not support VMs with snapshots")
    plan = []
    for wanted_disk in wanted:
        size_mb = wanted_disk.get("size_mb")
        if type(size_mb) is not int or size_mb <= 0:
            raise ValueError("resize requires positive Virtual Disk sizes in MiB from NetBox")
        disk = disks[wanted_disk["path"]]
        item = {"name": wanted_disk["name"], "path": wanted_disk["path"],
                "format": disk["format"], "target": disk["target"],
                "identity": _identity(Path(wanted_disk["path"])), "size_bytes": size_mb * 1024**2}
        actual = (_live_disk_info(config, name, disk["node"])["virtual-size"]
                  if state == "running" else _offline_info(item))
        if type(actual) is not int or actual <= 0:
            raise ValueError(f"resize cannot read a positive disk capacity: {item['path']}")
        _check_size(item, actual)
        item["original_bytes"] = actual
        plan.append(item)
    if len({tuple(item["identity"]) for item in plan}) != len(plan):
        raise ValueError("resize found multiple disks referring to the same image inode")
    _shared_disks(config, name, [item["identity"] for item in plan])
    return state, plan


def _read_journal(path: Path, vm: dict, config: dict, plan: list[dict]) -> dict | None:
    if path.is_symlink():
        raise ValueError(f"invalid resize journal: {path}")
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    fields = ("name", "path", "format", "target", "identity", "size_bytes")
    saved = data.get("disks") if isinstance(data, dict) else None
    if (not isinstance(saved, list) or data.get("version") != 1 or data.get("name") != vm["name"]
            or data.get("uuid") != vm["uuid"] or data.get("uri") != config["host"]["libvirt_uri"]
            or data.get("phase") not in ("stopping", "growing", "starting")
            or any(not isinstance(item, dict) or type(item.get("original_bytes")) is not int for item in saved)
            or [{key: item.get(key) for key in fields} for item in saved] != [
                {key: item[key] for key in fields} for item in plan]):
        raise ValueError(f"resize plan changed since operation started; inspect {path} and restore the original NetBox targets")
    for current, original in zip(plan, saved):
        if current["original_bytes"] < original["original_bytes"]:
            raise ValueError(f"resize image unexpectedly became smaller: {current['path']}")
    return data


@contextmanager
def _lock(path: Path):
    if path.parent.is_symlink():
        raise ValueError("resize state directory cannot be a symlink")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    descriptor = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("another resize is already running for this VM") from error
        yield
    finally:
        os.close(descriptor)


def _stop(config: dict, record: dict) -> None:
    if _virsh(config, "domstate", record["name"]) == "shut off":
        return
    patch_vm(config, record["id"], {"status": "offline", "changelog_message": "vmctl requested shutdown for disk resize"})
    _virsh(config, "shutdown", record["name"])
    deadline = time.monotonic() + 60
    while True:
        state = _virsh(config, "domstate", record["name"])
        if state == "shut off":
            return
        if state not in ("running", "in shutdown"):
            raise ValueError(f"resize: unexpected shutdown state {state!r}")
        if time.monotonic() >= deadline:
            raise ValueError(f"resize: {record['name']} did not shut down within 60 seconds; no disks resized in this attempt")
        time.sleep(2)


def resize_vm(vm: dict, record: dict, config: dict, project: Path, dry_run: bool) -> int:
    name = vm["name"]
    if not NAME_RE.fullmatch(name):
        raise ValueError("invalid VM name")
    if record.get("name") != name or not vm.get("uuid") or vm_serial_uuid(record) != vm["uuid"]:
        raise ValueError("resize: VM record/UUID differs from NetBox Serial")
    uri = urllib.parse.urlsplit(config["host"]["libvirt_uri"])
    if uri.netloc or uri.scheme not in ("qemu", "qemu+unix"):
        raise ValueError("resize needs a local libvirt URI; run vmctl on the hypervisor")
    if (project / "state" / "local-delete" / f"{name}.json").exists():
        raise ValueError("finish pending local deletion before resize")
    for tool in ("virsh", "qemu-img"):
        if not shutil.which(tool):
            raise ValueError(f"{tool} is required for resize")
    path = resize_journal(project, name)
    state, plan = _plan(vm, config)
    journal = _read_journal(path, vm, config, plan)
    growing = [item for item in plan if item["original_bytes"] < item["size_bytes"]]
    for item in plan:
        print(f"DISK {item['name']}: {item['path']}: {item['original_bytes']} -> {item['size_bytes']} bytes")
    if not growing and journal is None:
        print(f"UNCHANGED {name}: disk sizes already match NetBox")
        return 0
    if dry_run:
        finishing = journal and journal["phase"] == "starting" and not growing
        if state == "running" and not finishing:
            print(f"WOULD SHUT DOWN {name} and wait up to 60 seconds")
        if not finishing:
            print("WOULD VERIFY all image capacities and snapshots while the VM is stopped")
        for item in growing:
            print(shlex.join(["qemu-img", "resize", "-f", item["format"], item["path"], str(item["size_bytes"])]))
        if not (finishing and state == "running"):
            print(f"WOULD START {name}")
        print("WOULD VERIFY final disk capacities; guest filesystem growth is a separate step")
        return 0
    with _lock(path):
        # Recheck after acquiring the lock, including all disks before stopping.
        state, plan = _plan(vm, config)
        journal = _read_journal(path, vm, config, plan)
        if journal is None:
            if all(item["original_bytes"] == item["size_bytes"] for item in plan):
                print(f"UNCHANGED {name}: disk sizes already match NetBox")
                return 0
            journal = {"version": 1, "name": name, "uuid": vm["uuid"],
                       "uri": config["host"]["libvirt_uri"], "phase": "stopping", "disks": plan}
            _save_journal(path, journal)
        complete = all(item["original_bytes"] == item["size_bytes"] for item in plan)
        if not (journal["phase"] == "starting" and complete):
            _stop(config, record)
            stopped, current = _plan(vm, config)
            if stopped != "shut off":
                raise ValueError("VM restarted before offline resize")
            _read_journal(path, vm, config, current)
            # _plan inspects every offline image before any one is changed.
            journal["phase"] = "growing"
            _save_journal(path, journal)
            patch_vm(config, record["id"], {"status": "offline", "changelog_message": "vmctl requested offline disk growth"})
            for item in current:
                if _virsh(config, "domstate", name) != "shut off":
                    raise ValueError("VM must remain shut off during resize")
                actual = _offline_info(item)
                _check_size(item, actual)
                if actual < item["size_bytes"]:
                    try:
                        subprocess.run(["qemu-img", "resize", "-f", item["format"], item["path"], str(item["size_bytes"])],
                                       check=True, capture_output=True, text=True)
                    except subprocess.CalledProcessError as error:
                        raise ValueError(f"resize failed for {item['path']}: {(error.stderr or '').strip() or error}") from error
                if _offline_info(item) != item["size_bytes"]:
                    raise ValueError(f"image capacity differs after resize: {item['path']}")
            journal["phase"] = "starting"
            _save_journal(path, journal)
        patch_vm(config, record["id"], {"status": "active", "changelog_message": "vmctl requested start after disk resize"})
        if _virsh(config, "domstate", name) == "shut off":
            _virsh(config, "start", name)
        final_state, final_plan = _plan(vm, config)
        if final_state != "running" or any(item["original_bytes"] != item["size_bytes"] for item in final_plan):
            raise ValueError("resize start/capacity verification failed; repeat vmctl resize")
        path.unlink()
    print(f"Resized {name}: disk capacities match NetBox, VM is running. "
          "Check and expand partitions/LVM/filesystems inside the guest as needed.")
    return 0
