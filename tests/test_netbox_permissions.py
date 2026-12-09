import contextlib
import copy
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import netbox_permissions as permissions


class FakeAdmin:
    def __init__(self):
        self.tables = {
            "users/groups": {7: {"id": 7, "name": "operators", "description": "Existing group"}},
            "users/users": {11: {"id": 11, "username": "vmctl-beer", "groups": [7]}},
            "users/permissions": {19: {"id": 19, "name": "Manual permission", "groups": [7],
                                       "actions": ["view"], "constraints": {"pk": 42}}},
        }
        self.next_id = 100
        self.calls = []
        self.fail = None

    def expand(self, row):
        row = copy.deepcopy(row)
        for field in ("groups", "users"):
            if field in row:
                row[field] = [{"id": item} if isinstance(item, int) else item for item in row[field]]
        return row

    def list(self, path, **filters):
        self.calls.append(("GET", path, filters))
        return [self.expand(row) for row in self.tables[path.rstrip("/")].values()
                if all(row.get(key) == value for key, value in filters.items())]

    def request(self, method, path, payload=None):
        self.calls.append((method, path, copy.deepcopy(payload)))
        if self.fail and self.fail(method, path, payload):
            raise permissions.SetupError("HTTP 503: injected failure")
        parts = path.strip("/").split("/")
        object_id = int(parts.pop()) if parts[-1].isdigit() else None
        table = self.tables["/".join(parts)]
        if method == "GET":
            return self.expand(table[object_id])
        if method == "POST":
            self.next_id += 1
            row = {"id": self.next_id, **copy.deepcopy(payload)}
            table[row["id"]] = row
        elif method == "PATCH":
            row = table[object_id]
            row.update(copy.deepcopy(payload))
        else:
            raise AssertionError(method)
        return self.expand(row)

    def writes(self):
        return [item for item in self.calls if item[0] != "GET"]


class PermissionSetupTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAdmin()
        self.output = io.StringIO()
        redirected = contextlib.redirect_stdout(self.output)
        redirected.__enter__()
        self.addCleanup(redirected.__exit__, None, None, None)

    def ensure(self, **kwargs):
        return permissions.ensure_permissions(self.api, usernames=["vmctl-beer"], **kwargs)

    def managed(self):
        return [row for row in self.api.tables["users/permissions"].values()
                if row.get("description") == permissions.MANAGED_DESCRIPTION]

    def test_creates_the_documented_rules_and_adds_user_without_replacing_other_memberships(self):
        manual = copy.deepcopy(self.api.tables["users/permissions"][19])
        self.assertEqual(self.ensure(), {"created": 16, "updated": 0, "unchanged": 0})
        rules = self.managed()
        self.assertEqual(len(rules), 16)
        group = next(row for row in self.api.tables["users/groups"].values() if row["name"] == "vmctl-hosts")
        self.assertEqual(set(self.api.tables["users/users"][11]["groups"]), {7, group["id"]})
        self.assertTrue(all(row["groups"] == [group["id"]] and row["users"] == [] for row in rules))
        self.assertEqual(self.api.tables["users/permissions"][19], manual)
        tap = next(row for row in rules if row["name"].endswith("/tap-manage"))
        self.assertEqual(tap["constraints"], {"device__owner__users": "$user", "type": "virtual"})
        self.assertEqual(tap["actions"], ["add", "change", "delete"])
        ip = next(row for row in rules if row["object_types"] == ["ipam.ipaddress"])
        self.assertEqual(ip["actions"], ["view"])
        self.assertIn({"interface__device__owner__users": "$user"}, ip["constraints"])
        self.assertFalse(any(kind.startswith("users.") for row in rules for kind in row["object_types"]))

    def test_repeated_run_is_read_only_even_when_api_reorders_many_to_many_values(self):
        self.ensure()
        for row in self.managed():
            row["object_types"].reverse()
            row["actions"].reverse()
        snapshot = copy.deepcopy(self.api.tables)
        self.api.calls.clear()
        self.assertEqual(self.ensure(), {"created": 0, "updated": 0, "unchanged": 16})
        self.assertEqual(self.api.writes(), [])
        self.assertEqual(self.api.tables, snapshot)

    def test_dry_run_does_not_create_group_permissions_or_memberships(self):
        snapshot = copy.deepcopy(self.api.tables)
        self.assertEqual(self.ensure(dry_run=True), {"created": 16, "updated": 0, "unchanged": 0})
        self.assertEqual(self.api.tables, snapshot)
        self.assertEqual(self.api.writes(), [])
        self.assertIn("WOULD CREATE group vmctl-hosts", self.output.getvalue())
        self.assertIn("WOULD ADD membership vmctl-beer", self.output.getvalue())
        self.assertIn("Constraints:", self.output.getvalue())

    def test_existing_group_is_reused_without_overwriting_its_description(self):
        self.api.tables["users/groups"][8] = {"id": 8, "name": "vmctl-hosts", "description": "Administrator note"}
        self.ensure()
        self.assertEqual(self.api.tables["users/groups"][8]["description"], "Administrator note")
        self.assertFalse(any(method == "POST" and path == "users/groups/" for method, path, _ in self.api.writes()))

    def test_repairs_only_the_changed_managed_rule(self):
        self.ensure()
        tap = next(row for row in self.managed() if row["name"].endswith("/tap-manage"))
        tap.update(enabled=False, constraints={}, actions=["view", "change"])
        self.api.calls.clear()
        self.assertEqual(self.ensure(), {"created": 0, "updated": 1, "unchanged": 15})
        writes = self.api.writes()
        self.assertEqual([(method, path) for method, path, _ in writes], [
            ("PATCH", f"users/permissions/{tap['id']}/")])
        self.assertEqual(tap["constraints"]["type"], "virtual")
        self.assertTrue(tap["enabled"])
        self.assertNotIn("view", tap["actions"])

    def test_dry_run_of_existing_rule_updates_preserves_netbox_state(self):
        self.ensure()
        self.managed()[0].update(enabled=False, constraints={})
        snapshot = copy.deepcopy(self.api.tables)
        self.api.calls.clear()
        self.assertEqual(self.ensure(dry_run=True), {"created": 0, "updated": 1, "unchanged": 15})
        self.assertEqual(self.api.tables, snapshot)
        self.assertEqual(self.api.writes(), [])
        self.assertIn("WOULD UPDATE permission", self.output.getvalue())

    def test_missing_user_and_ambiguous_names_fail_before_any_writes(self):
        for fault in ("user", "group", "permission"):
            with self.subTest(fault=fault):
                self.api = FakeAdmin()
                if fault == "user":
                    self.api.tables["users/users"].clear()
                elif fault == "group":
                    self.api.tables["users/groups"].update({
                        pk: {"id": pk, "name": "vmctl-hosts"} for pk in (8, 9)})
                else:
                    name = permissions.permission_rules("vmctl-hosts")[0]["name"]
                    self.api.tables["users/permissions"].update({
                        pk: {"id": pk, "name": name} for pk in (8, 9)})
                with self.assertRaises(permissions.SetupError):
                    self.ensure()
                self.assertEqual(self.api.writes(), [])

    def test_does_not_take_over_a_same_named_manual_or_shared_permission(self):
        for conflict in ("description", "groups", "users"):
            with self.subTest(conflict=conflict):
                self.api = FakeAdmin()
                rule = permissions.permission_rules("vmctl-hosts")[0]
                row = {"id": 20, **rule, "groups": [], "users": []}
                row[conflict] = {"description": "Manual rule", "groups": [7], "users": [11]}[conflict]
                self.api.tables["users/permissions"][20] = row
                with self.assertRaisesRegex(permissions.SetupError, "занято"):
                    self.ensure()
                self.assertEqual(self.api.writes(), [])

    def test_partial_run_can_resume_without_duplicate_permissions(self):
        self.api.fail = lambda method, path, payload: (method == "POST" and path == "users/permissions/"
                                                     and payload["object_types"] == ["vpn.l2vpn"])
        with self.assertRaises(permissions.SetupError):
            self.ensure()
        self.assertTrue(self.managed())
        self.assertEqual(self.api.tables["users/users"][11]["groups"], [7])
        self.api.fail = None
        self.ensure()
        self.assertEqual(len(self.managed()), 16)
        self.assertEqual(len({row["name"] for row in self.managed()}), 16)
        self.assertEqual(len(self.api.tables["users/groups"]), 2)

    def test_optional_config_context_permission_is_limited_to_requested_ids_and_can_be_updated(self):
        self.ensure(context_ids=[12, 11, 12])
        context = next(row for row in self.managed() if row["object_types"] == ["extras.configcontext"])
        self.assertEqual(context["constraints"], {"pk__in": [11, 12]})
        self.api.calls.clear()
        self.assertEqual(self.ensure(context_ids=[13]), {"created": 0, "updated": 1, "unchanged": 16})
        self.assertEqual(context["constraints"], {"pk__in": [13]})
        self.assertEqual(len(self.api.writes()), 1)

    def test_invalid_rule_inputs_fail_before_reading_or_writing_netbox(self):
        for kwargs in ({"group_name": ""}, {"group_name": "x" * 100}, {"context_ids": [0]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(permissions.SetupError):
                permissions.ensure_permissions(self.api, **kwargs)
            self.assertEqual(self.api.calls, [])


class AdministratorClientTests(unittest.TestCase):
    def test_explicit_admin_token_is_used_even_when_regular_host_token_is_in_environment(self):
        for token, scheme in (("nbt_admin-secret", "Bearer"), ("admin-secret", "Token")):
            with self.subTest(scheme=scheme), patch.dict(os.environ, {"NETBOX_TOKEN": "HOST_SECRET"}), \
                    patch("netbox_permissions.urllib.request.urlopen", return_value=io.BytesIO(b"{}")) as request:
                permissions.NetBoxAdmin("https://netbox.example", token).request("GET", "users/groups/")
            call = request.call_args.args[0]
            self.assertEqual(call.get_header("Authorization"), f"{scheme} {token}")

    def test_pagination_follows_relative_next_but_rejects_other_origins(self):
        api = permissions.NetBoxAdmin("https://netbox.example/netbox", "admin-secret")
        with patch.object(api, "request", side_effect=[
            {"results": [{"id": 1}], "next": "?offset=100&limit=100"},
            {"results": [{"id": 2}], "next": None},
        ]) as request:
            self.assertEqual(api.list("users/groups/", name="vmctl-hosts"), [{"id": 1}, {"id": 2}])
        self.assertEqual(request.call_args.args, ("GET", "users/groups/?offset=100&limit=100"))
        for url in ("https://other.example/api/users/groups/", "http://netbox.example/netbox/api/users/groups/",
                    "https://netbox.example/outside/"):
            with self.subTest(url=url), patch.object(api, "request", return_value={"results": [], "next": url}), \
                    self.assertRaises(permissions.SetupError):
                api.list("users/groups/")

    def test_token_is_redacted_from_http_errors(self):
        token = "nbt_ADMIN_SECRET"
        error = urllib.error.HTTPError("https://netbox.example/api/users/groups/", 403, "Forbidden", {},
                                       io.BytesIO(f"denied {token}".encode()))
        with patch("netbox_permissions.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(permissions.SetupError) as raised:
                permissions.NetBoxAdmin("https://netbox.example", token).request("GET", "users/groups/")
        self.assertIn("HTTP 403", str(raised.exception))
        self.assertNotIn(token, str(raised.exception))

    def test_regular_host_token_and_config_inline_key_are_not_used_for_bootstrap(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('[netbox]\nurl="https://netbox.example"\nkey="HOST_SECRET"\n')
            with patch.dict(os.environ, {"NETBOX_TOKEN": "HOST_SECRET"}, clear=True), \
                    patch("netbox_permissions.sys.stdin.isatty", return_value=False), \
                    patch("netbox_permissions.NetBoxAdmin") as api, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(permissions.main(["--config", str(config), "--dry-run"]), 1)
            api.assert_not_called()
            self.assertIn("NETBOX_ADMIN_TOKEN", errors.getvalue())
            self.assertNotIn("HOST_SECRET", errors.getvalue())

    def test_main_uses_url_from_config_and_dedicated_admin_environment_token(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('[netbox]\nurl="https://netbox.example"\nkey="HOST_SECRET"\n')
            with patch.dict(os.environ, {"NETBOX_TOKEN": "HOST_SECRET", "NETBOX_ADMIN_TOKEN": "ADMIN_SECRET"}), \
                    patch("netbox_permissions.NetBoxAdmin") as api, patch("netbox_permissions.ensure_permissions") as ensure:
                self.assertEqual(permissions.main(["--config", str(config), "--user", "vmctl-beer", "--dry-run"]), 0)
            api.assert_called_once_with("https://netbox.example", "ADMIN_SECRET")
            self.assertEqual(ensure.call_args.kwargs["usernames"], ["vmctl-beer"])
            self.assertTrue(ensure.call_args.kwargs["dry_run"])

    def test_administrator_token_file_requires_private_permissions_and_overrides_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "admin.key"
            path.write_text("FILE_SECRET\n")
            path.chmod(0o600)
            with patch.dict(os.environ, {"NETBOX_ADMIN_TOKEN": "ENV_SECRET"}):
                self.assertEqual(permissions.admin_token(path), "FILE_SECRET")
            path.chmod(0o640)
            with self.assertRaisesRegex(permissions.SetupError, "chmod 600"):
                permissions.admin_token(path)

    def test_invalid_url_is_rejected(self):
        for url in ("http://netbox.example", "https:///", "https://user:secret@netbox.example", "https://netbox.example?a=1"):
            with self.subTest(url=url), self.assertRaises(permissions.SetupError):
                permissions.NetBoxAdmin(url, "ADMIN_SECRET")


if __name__ == "__main__":
    unittest.main()
