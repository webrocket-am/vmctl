"""Bootstrap vmctl host permissions using a separate NetBox administrator token."""

import argparse
import copy
import getpass
import json
import os
from pathlib import Path
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_CONFIG = Path(__file__).with_name("config.toml")
MANAGED_DESCRIPTION = "Managed by vmctl/netbox_permissions.py"
CRUD = ["view", "add", "change", "delete"]
HOST = {"device__owner__users": "$user"}
VM_HOST = {"virtual_machine__device__owner__users": "$user"}
PERMISSIONS = (
    ("device-view", ["dcim.device"], ["view"], {"owner__users": "$user"}),
    ("vm-manage", ["virtualization.virtualmachine"], CRUD, HOST),
    ("components-manage", ["virtualization.virtualdisk", "virtualization.vminterface"], CRUD, VM_HOST),
    ("mac-manage", ["dcim.macaddress"], CRUD, {"vminterface__virtual_machine__device__owner__users": "$user"}),
    ("ip-view", ["ipam.ipaddress"], ["view"], [
        {"vminterface__virtual_machine__device__owner__users": "$user"},
        {"interface__device__owner__users": "$user"}]),
    ("host-interfaces-view", ["dcim.interface"], ["view"], HOST),
    ("tap-manage", ["dcim.interface"], ["add", "change", "delete"], {**HOST, "type": "virtual"}),
    ("epl-manage", ["vpn.l2vpn"], CRUD, {"owner__users": "$user", "type": "epl"}),
    ("terminations-view", ["vpn.l2vpntermination"], ["view"], [
        {"l2vpn__owner__users": "$user"}, {"interface__device__owner__users": "$user"},
        {"vminterface__virtual_machine__device__owner__users": "$user"}]),
    ("terminations-manage", ["vpn.l2vpntermination"], ["add", "change", "delete"],
     {"l2vpn__owner__users": "$user", "l2vpn__type": "epl"}),
    ("tag-view", ["extras.tag"], ["view"], {"slug": "vmctl-managed"}),
    ("vlan-view", ["ipam.vlan"], ["view"], {"interfaces_as_untagged__device__owner__users": "$user"}),
    ("vlan-group-view", ["ipam.vlangroup"], ["view"], {"vlans__interfaces_as_untagged__device__owner__users": "$user"}),
    ("prefix-view", ["ipam.prefix"], ["view"], {"vlan__interfaces_as_untagged__device__owner__users": "$user"}),
    ("contacts-assignments-view", ["tenancy.contactassignment"], ["view"], {"role__slug": "coreroot"}),
    ("contacts-view", ["tenancy.contact"], ["view"], {"assignments__role__slug": "coreroot"}),
)


class SetupError(Exception):
    pass


class NetBoxAdmin:
    """Explicit credentials: never consult the regular vmctl host token."""

    def __init__(self, url: str, token: str):
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise SetupError("укажите HTTPS URL NetBox без токена, query или fragment")
        self.base = url.rstrip("/") + "/api/"
        self.token = token

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        scheme = "Bearer" if self.token.startswith("nbt_") else "Token"
        headers = {"Authorization": f"{scheme} {self.token}", "Accept": "application/json"}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as error:
            with error:
                detail = error.read(500).decode("utf-8", errors="replace").replace(self.token, "<скрыт>")
            raise SetupError(f"{method} {path}: HTTP {error.code}: {detail}") from error
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise SetupError(str(error).replace(self.token, "<скрыт>")) from error

    def list(self, path: str, **filters) -> list[dict]:
        path += "?" + urllib.parse.urlencode({**filters, "limit": 100})
        records = []
        while path:
            page = self.request("GET", path)
            if not isinstance(page, dict) or not isinstance(page.get("results"), list):
                raise SetupError(f"неожиданный формат списка NetBox: {path}")
            records.extend(page["results"])
            next_url = page.get("next")
            if not next_url:
                break
            next_url = urllib.parse.urljoin(self.base + path, next_url)
            base, following = urllib.parse.urlsplit(self.base), urllib.parse.urlsplit(next_url)
            if ((base.scheme, base.netloc) != (following.scheme, following.netloc)
                    or not following.path.startswith(base.path)):
                raise SetupError("NetBox вернул чужой URL следующей страницы")
            path = following.path.removeprefix(base.path) + ("?" + following.query if following.query else "")
        return records


def permission_rules(group: str, context_ids: list[int] | None = None) -> list[dict]:
    if not group or group != group.strip():
        raise SetupError("имя группы должно быть непустым, без пробелов по краям")
    rules = [
        {"name": f"vmctl/{group}/{key}", "description": MANAGED_DESCRIPTION,
         "enabled": True, "object_types": list(types), "actions": list(actions),
         "constraints": copy.deepcopy(constraints)}
        for key, types, actions, constraints in PERMISSIONS
    ]
    if context_ids:
        if any(type(value) is not int or value <= 0 for value in context_ids):
            raise SetupError("ID Config Context должен быть положительным целым числом")
        rules.append({"name": f"vmctl/{group}/config-contexts-view", "description": MANAGED_DESCRIPTION,
                      "enabled": True, "object_types": ["extras.configcontext"], "actions": ["view"],
                      "constraints": {"pk__in": sorted(set(context_ids))}})
    if any(len(rule["name"]) > 100 for rule in rules):
        raise SetupError("имя группы слишком длинное для имён Object Permissions (максимум 100 символов)")
    return rules


def _named(api: NetBoxAdmin, path: str, field: str, value: str) -> dict | None:
    matches = [item for item in api.list(path, **{field: value}) if item.get(field) == value]
    if len(matches) > 1:
        raise SetupError(f"несколько объектов {path} с {field}={value!r}; устраните дубликаты")
    return matches[0] if matches else None


def _ids(values: list) -> set[int]:
    return {value["id"] if isinstance(value, dict) else value for value in values}


def _changes(current: dict, desired: dict) -> dict:
    changes = {}
    for field, wanted in desired.items():
        observed = current.get(field)
        if field in ("groups", "users"):
            same = _ids(observed or []) == _ids(wanted)
        elif field in ("object_types", "actions"):
            same = set(observed or []) == set(wanted)
        else:
            same = observed == wanted
        if not same:
            changes[field] = wanted
    return changes


def ensure_permissions(api: NetBoxAdmin, group_name: str = "vmctl-hosts", *,
                       usernames: list[str] | None = None, context_ids: list[int] | None = None,
                       dry_run: bool = False) -> dict:
    """Plan all named objects before writing; retry partial runs without duplicates."""
    rules = permission_rules(group_name, context_ids)
    group = _named(api, "users/groups/", "name", group_name)
    group_id = group["id"] if group else None
    users = []
    for username in dict.fromkeys(usernames or []):
        user = _named(api, "users/users/", "username", username)
        if user is None:
            raise SetupError(f"пользователь {username!r} не найден; создайте его в NetBox")
        users.append(user)
    plan = []
    for rule in rules:
        existing = _named(api, "users/permissions/", "name", rule["name"])
        if existing:
            groups = _ids(existing.get("groups") or [])
            if (existing.get("description") != MANAGED_DESCRIPTION or existing.get("users")
                    or groups and groups != {group_id}):
                raise SetupError(f"правило {rule['name']!r} занято ручным правилом или другой группой/пользователем")
        plan.append((rule, existing))

    if group is None:
        print(f"{'WOULD CREATE' if dry_run else 'CREATE'} group {group_name}")
        if not dry_run:
            group = api.request("POST", "users/groups/", {"name": group_name})
            group_id = group["id"]
    else:
        print(f"UNCHANGED group {group_name} (ID {group_id})")
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    for rule, existing in plan:
        desired = {**rule, "groups": [group_id] if group_id is not None else [], "users": []}
        changes = _changes(existing, desired) if existing is not None else desired
        if group_id is None and existing is not None:
            changes["groups"] = []  # In dry-run the new group's ID is not allocated yet.
        action = "CREATE" if existing is None else "UPDATE" if changes else "UNCHANGED"
        counts[{"CREATE": "created", "UPDATE": "updated", "UNCHANGED": "unchanged"}[action]] += 1
        print(f"{'WOULD ' if dry_run and changes else ''}{action} permission {rule['name']}")
        if changes:
            print(f"  {', '.join(rule['object_types'])}: {', '.join(rule['actions'])}")
            print("  Constraints: " + json.dumps(rule["constraints"], ensure_ascii=False, sort_keys=True))
            if not dry_run:
                if existing is None:
                    api.request("POST", "users/permissions/", desired)
                else:
                    api.request("PATCH", f"users/permissions/{existing['id']}/", changes)
    for user in users:
        if not dry_run:
            user = api.request("GET", f"users/users/{user['id']}/")
        groups = _ids(user.get("groups") or [])
        if group_id in groups:
            print(f"UNCHANGED membership {user['username']} -> {group_name}")
        else:
            print(f"{'WOULD ADD' if dry_run else 'ADD'} membership {user['username']} -> {group_name}")
            if not dry_run:
                api.request("PATCH", f"users/users/{user['id']}/", {"groups": sorted(groups | {group_id})})
    print(f"Permissions{' plan' if dry_run else ''}: {counts['created']} created, "
          f"{counts['updated']} updated, {counts['unchanged']} unchanged")
    return counts


def admin_token(path: Path | None) -> str:
    if path is not None:
        if path.stat().st_mode & 0o077:
            raise SetupError(f"защитите административный токен: chmod 600 {path}")
        token = path.read_text(encoding="utf-8").strip()
    elif os.environ.get("NETBOX_ADMIN_TOKEN"):
        token = os.environ["NETBOX_ADMIN_TOKEN"].strip()
    elif sys.stdin.isatty():
        token = getpass.getpass("Административный API-токен NetBox: ").strip()
    else:
        raise SetupError("задайте NETBOX_ADMIN_TOKEN или --token-file с административным токеном")
    if not token or any(char in token for char in ("\n", "\r")):
        raise SetupError("административный токен должен быть непустой однострочной строкой")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Создать/обновить группу и права vmctl в NetBox 4.5+.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, metavar="ФАЙЛ",
                        help="config.toml для чтения только netbox.url; по умолчанию рядом со скриптом")
    parser.add_argument("--url", help="HTTPS URL NetBox вместо значения из config.toml")
    parser.add_argument("--token-file", type=Path, metavar="ФАЙЛ",
                        help="файл административного токена с правами 600; иначе NETBOX_ADMIN_TOKEN или скрытый ввод")
    parser.add_argument("--group", default="vmctl-hosts", help="группа хостов (по умолчанию vmctl-hosts)")
    parser.add_argument("--user", action="append", default=[], metavar="ИМЯ",
                        help="добавить существующего пользователя в группу; можно повторять")
    parser.add_argument("--context-id", action="append", type=int, default=[], metavar="ID",
                        help="дополнительно разрешить просмотр указанного Config Context; можно повторять")
    parser.add_argument("--dry-run", action="store_true", help="показать план без записи в NetBox")
    args = parser.parse_args(argv)
    try:
        url = args.url
        if not url:
            with args.config.open("rb") as file:
                settings = tomllib.load(file).get("netbox") or {}
            if not isinstance(settings, dict):
                raise SetupError("секция netbox в config.toml должна быть объектом")
            url = settings.get("url")
        if not isinstance(url, str) or not url:
            raise SetupError("задайте --url или netbox.url в config.toml")
        api = NetBoxAdmin(url, admin_token(args.token_file))
        ensure_permissions(api, args.group, usernames=args.user, context_ids=args.context_id, dry_run=args.dry_run)
        return 0
    except (SetupError, OSError, ValueError) as error:
        print(f"Ошибка настройки прав: {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("Настройка прав отменена", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
