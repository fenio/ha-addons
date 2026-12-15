"""Tests for Unbound settings backup validation and file rollback."""

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


class _FakeFlask:
    def __init__(self, _name):
        self.config = {}

    def route(self, *_args, **_kwargs):
        return lambda function: function


fake_flask = types.ModuleType("flask")
fake_flask.Flask = _FakeFlask
fake_flask.jsonify = lambda value, *args, **kwargs: value
fake_flask.render_template = lambda *args, **kwargs: ""
fake_flask.request = types.SimpleNamespace()
sys.modules.setdefault("flask", fake_flask)

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
os.environ["UNBOUND_CONFIG_GEN_PATH"] = str(WEB_DIR / "config_gen.py")
spec = importlib.util.spec_from_file_location("unbound_app", WEB_DIR / "app.py")
unbound_app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unbound_app)


def _valid_backup():
    return {
        "format": unbound_app.SETTINGS_BACKUP_FORMAT,
        "version": unbound_app.SETTINGS_BACKUP_VERSION,
        "config": {
            key: schema["default"]
            for key, schema in unbound_app.config_gen.CONFIG_SCHEMA.items()
        },
        "blocklists": ["https://example.com/hosts"],
        "whitelist": ["allowed.example"],
        "local_records": [
            {"hostname": "server.home", "ip": "192.168.1.10"},
        ],
        "stub_zones": [
            {"name": "home", "addr": "192.168.1.1"},
        ],
        "custom_files": {"unbound-overlay.conf": "private-address: 10.0.0.0/8\n"},
    }


class BackupValidationTests(unittest.TestCase):
    def test_valid_backup_is_normalized(self):
        backup, errors = unbound_app.validate_settings_backup(_valid_backup())

        self.assertEqual([], errors)
        self.assertEqual("server.home", backup["local_records"][0]["hostname"])
        self.assertFalse(backup["local_records"][0]["allow_acme_challenge"])
        self.assertEqual(
            set(unbound_app.config_gen.CONFIG_SCHEMA), set(backup["config"])
        )

    def test_version_one_backup_defaults_acme_challenge_to_disabled(self):
        data = _valid_backup()
        data["version"] = 1

        backup, errors = unbound_app.validate_settings_backup(data)

        self.assertEqual([], errors)
        self.assertFalse(backup["local_records"][0]["allow_acme_challenge"])

    def test_acme_challenge_option_is_preserved_and_must_be_boolean(self):
        data = _valid_backup()
        data["local_records"][0]["allow_acme_challenge"] = True

        backup, errors = unbound_app.validate_settings_backup(data)

        self.assertEqual([], errors)
        self.assertTrue(backup["local_records"][0]["allow_acme_challenge"])

        data["local_records"][0]["allow_acme_challenge"] = "yes"
        backup, errors = unbound_app.validate_settings_backup(data)
        self.assertIsNone(backup)
        self.assertTrue(any("allow_acme_challenge" in error for error in errors))

    def test_invalid_format_and_content_are_rejected(self):
        data = _valid_backup()
        data["version"] = 99
        data["local_records"] = [{"hostname": "missing-ip"}]
        data["custom_files"] = {"arbitrary.conf": "server:\n"}

        backup, errors = unbound_app.validate_settings_backup(data)

        self.assertIsNone(backup)
        self.assertTrue(any("Unsupported backup version" in error for error in errors))
        self.assertTrue(any("local_records" in error for error in errors))
        self.assertTrue(any("unknown files" in error for error in errors))

    def test_missing_config_values_use_current_defaults(self):
        data = _valid_backup()
        data["config"] = {"num_threads": 4}

        backup, errors = unbound_app.validate_settings_backup(data)

        self.assertEqual([], errors)
        self.assertEqual(4, backup["config"]["num_threads"])
        self.assertTrue(backup["config"]["enable_dnssec"])
        self.assertFalse(backup["config"]["allow_large_blocklists"])

    def test_blocklist_urls_cannot_be_curl_options(self):
        data = _valid_backup()
        data["blocklists"] = ["--config=/config/unbound.conf"]

        backup, errors = unbound_app.validate_settings_backup(data)

        self.assertIsNone(backup)
        self.assertTrue(any("HTTP or HTTPS" in error for error in errors))

    def test_custom_mode_requires_custom_config_file(self):
        data = _valid_backup()
        data["config"]["custom_config"] = True
        data["custom_files"] = {}

        backup, errors = unbound_app.validate_settings_backup(data)

        self.assertIsNone(backup)
        self.assertTrue(any("requires" in error for error in errors))


class BackupFileTests(unittest.TestCase):
    def test_export_includes_state_and_known_custom_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = {
                "config": root / "config.json",
                "blocklists": root / "blocklists.json",
                "whitelist": root / "whitelist.json",
                "records": root / "local_records.json",
                "zones": root / "stub_zones.json",
                "custom": root / "unbound-overlay.conf",
            }
            paths["config"].write_text(json.dumps({"num_threads": 3}))
            paths["blocklists"].write_text('["https://example.com/hosts"]')
            paths["whitelist"].write_text('["allowed.example"]')
            paths["records"].write_text("[]")
            paths["zones"].write_text("[]")
            paths["custom"].write_text("private-address: 10.0.0.0/8\n")

            old_values = (
                unbound_app.config_gen.CONFIG_FILE,
                unbound_app.BLOCKLISTS_FILE,
                unbound_app.WHITELIST_FILE,
                unbound_app.LOCAL_RECORDS_FILE,
                unbound_app.STUB_ZONES_FILE,
                unbound_app.SETTINGS_BACKUP_FILES,
            )
            try:
                unbound_app.config_gen.CONFIG_FILE = str(paths["config"])
                unbound_app.BLOCKLISTS_FILE = str(paths["blocklists"])
                unbound_app.WHITELIST_FILE = str(paths["whitelist"])
                unbound_app.LOCAL_RECORDS_FILE = str(paths["records"])
                unbound_app.STUB_ZONES_FILE = str(paths["zones"])
                unbound_app.SETTINGS_BACKUP_FILES = {
                    "unbound-overlay.conf": str(paths["custom"]),
                }

                backup = unbound_app.create_settings_backup()
            finally:
                (
                    unbound_app.config_gen.CONFIG_FILE,
                    unbound_app.BLOCKLISTS_FILE,
                    unbound_app.WHITELIST_FILE,
                    unbound_app.LOCAL_RECORDS_FILE,
                    unbound_app.STUB_ZONES_FILE,
                    unbound_app.SETTINGS_BACKUP_FILES,
                ) = old_values

            self.assertEqual(3, backup["config"]["num_threads"])
            self.assertEqual(["allowed.example"], backup["whitelist"])
            self.assertIn("unbound-overlay.conf", backup["custom_files"])

    def test_snapshot_restores_replaced_and_deleted_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "existing.json"
            created = Path(tmp) / "created.json"
            existing.write_bytes(b"old\n")
            existing.chmod(0o600)
            snapshot = unbound_app._snapshot_files([str(existing), str(created)])

            unbound_app._write_bytes_atomic(str(existing), b"new\n")
            unbound_app._write_bytes_atomic(str(created), b"created\n")
            unbound_app._restore_files(snapshot)

            self.assertEqual(b"old\n", existing.read_bytes())
            self.assertEqual(0o600, existing.stat().st_mode & 0o777)
            self.assertFalse(created.exists())


class LocalRecordTests(unittest.TestCase):
    def test_generated_config_preserves_legacy_behavior(self):
        content = unbound_app.config_gen.generate_local_records_conf([
            {"hostname": "nas.example.com", "ip": "192.168.1.10"},
        ])

        self.assertEqual(
            'local-zone: "nas.example.com." redirect\n'
            'local-data: "nas.example.com. A 192.168.1.10"\n',
            content,
        )

    def test_generated_config_adds_specific_acme_exceptions(self):
        content = unbound_app.config_gen.generate_local_records_conf([
            {
                "hostname": "0f.ee",
                "ip": "192.168.1.1",
                "allow_acme_challenge": False,
            },
            {
                "hostname": "nas.0f.ee",
                "ip": "192.168.1.10",
                "allow_acme_challenge": True,
            },
        ])

        self.assertIn('local-zone: "0f.ee." redirect\n', content)
        self.assertIn('local-zone: "nas.0f.ee." redirect\n', content)
        self.assertIn(
            'local-zone: "_acme-challenge.nas.0f.ee." transparent\n',
            content,
        )
        self.assertNotIn('local-zone: "_acme-challenge.0f.ee." transparent', content)

    def test_update_toggles_acme_exception_for_existing_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records_file = root / "local_records.json"
            records_conf = root / "local_records.conf"
            records_file.write_text(
                json.dumps([{"hostname": "nas.0f.ee", "ip": "10.10.20.100"}])
            )

            with (
                patch.object(unbound_app, "LOCAL_RECORDS_FILE", str(records_file)),
                patch.object(unbound_app, "LOCAL_RECORDS_CONF", str(records_conf)),
                patch.object(
                    unbound_app.request,
                    "get_json",
                    return_value={"allow_acme_challenge": True},
                    create=True,
                ),
                patch.object(
                    unbound_app,
                    "run_unbound_control",
                    return_value=("ok", True),
                ) as reload_unbound,
            ):
                response = unbound_app.api_local_records_update(0)

            self.assertTrue(response["allow_acme_challenge"])
            self.assertTrue(
                json.loads(records_file.read_text())[0]["allow_acme_challenge"]
            )
            self.assertIn(
                'local-zone: "_acme-challenge.nas.0f.ee." transparent',
                records_conf.read_text(),
            )
            reload_unbound.assert_called_once_with(["reload"], retries=1)

    def test_add_restores_previous_records_when_reload_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records_file = root / "local_records.json"
            records_conf = root / "local_records.conf"
            original = {"hostname": "router.0f.ee", "ip": "10.10.10.1"}
            records_file.write_text(json.dumps([original]))

            with (
                patch.object(unbound_app, "LOCAL_RECORDS_FILE", str(records_file)),
                patch.object(unbound_app, "LOCAL_RECORDS_CONF", str(records_conf)),
                patch.object(
                    unbound_app.request,
                    "get_json",
                    return_value={
                        "hostname": "nas.0f.ee",
                        "ip": "10.10.20.100",
                        "allow_acme_challenge": True,
                    },
                    create=True,
                ),
                patch.object(
                    unbound_app,
                    "run_unbound_control",
                    side_effect=[("reload failed", False), ("ok", True)],
                ) as reload_unbound,
            ):
                response, status = unbound_app.api_local_records_add()

            self.assertEqual(500, status)
            self.assertIn("new record was removed", response["error"])
            self.assertEqual([original], json.loads(records_file.read_text()))
            self.assertNotIn("_acme-challenge", records_conf.read_text())
            self.assertEqual(2, reload_unbound.call_count)

    def test_update_restores_previous_setting_when_reload_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records_file = root / "local_records.json"
            records_conf = root / "local_records.conf"
            original = {"hostname": "nas.0f.ee", "ip": "10.10.20.100"}
            records_file.write_text(json.dumps([original]))

            with (
                patch.object(unbound_app, "LOCAL_RECORDS_FILE", str(records_file)),
                patch.object(unbound_app, "LOCAL_RECORDS_CONF", str(records_conf)),
                patch.object(
                    unbound_app.request,
                    "get_json",
                    return_value={"allow_acme_challenge": True},
                    create=True,
                ),
                patch.object(
                    unbound_app,
                    "run_unbound_control",
                    side_effect=[("reload failed", False), ("ok", True)],
                ) as reload_unbound,
            ):
                response, status = unbound_app.api_local_records_update(0)

            self.assertEqual(500, status)
            self.assertIn("previous setting was restored", response["error"])
            self.assertEqual([original], json.loads(records_file.read_text()))
            self.assertNotIn("_acme-challenge", records_conf.read_text())
            self.assertEqual(2, reload_unbound.call_count)

    def test_remove_restores_record_when_reload_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records_file = root / "local_records.json"
            records_conf = root / "local_records.conf"
            original = {
                "hostname": "nas.0f.ee",
                "ip": "10.10.20.100",
                "allow_acme_challenge": True,
            }
            records_file.write_text(json.dumps([original]))

            with (
                patch.object(unbound_app, "LOCAL_RECORDS_FILE", str(records_file)),
                patch.object(unbound_app, "LOCAL_RECORDS_CONF", str(records_conf)),
                patch.object(
                    unbound_app,
                    "run_unbound_control",
                    side_effect=[("reload failed", False), ("ok", True)],
                ) as reload_unbound,
            ):
                response, status = unbound_app.api_local_records_remove(0)

            self.assertEqual(500, status)
            self.assertIn("record was restored", response["error"])
            self.assertEqual([original], json.loads(records_file.read_text()))
            self.assertIn("_acme-challenge", records_conf.read_text())
            self.assertEqual(2, reload_unbound.call_count)


class StubZoneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.zones_file = root / "stub_zones.json"
        self.config_file = root / "config.json"
        self.conf = root / "unbound.conf"
        self._write([{"name": "fritz.box", "addr": "192.168.178.1"}])
        self._set_dnssec(True)
        for target, name, value in (
            (unbound_app, "STUB_ZONES_FILE", self.zones_file),
            (unbound_app.config_gen, "STUB_ZONES_FILE", self.zones_file),
            (unbound_app.config_gen, "CONFIG_FILE", self.config_file),
            (unbound_app.config_gen, "UNBOUND_CONF", self.conf),
        ):
            patcher = patch.object(target, name, str(value))
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write(self, zones):
        self.zones_file.write_text(json.dumps(zones))

    def _set_dnssec(self, enabled):
        self.config_file.write_text(json.dumps({"enable_dnssec": enabled}))

    def _generate(self):
        unbound_app.config_gen.write_unbound_conf()
        return self.conf.read_text()

    def _patch_zone(self, value, reloads=(("ok", True),)):
        request = types.SimpleNamespace(get_json=lambda: {"domain_insecure": value})
        with (
            patch.object(unbound_app, "request", request),
            patch.object(unbound_app, "run_unbound_control", side_effect=list(reloads)),
        ):
            return unbound_app.api_stub_zones_update(0)

    def test_domain_insecure_is_generated_in_server_block(self):
        self._write([
            {"name": "fritz.box", "addr": "192.168.178.1", "domain_insecure": True},
            {"name": "home.lan", "addr": "192.168.1.1"},
        ])
        conf = self._generate()

        self.assertEqual(1, conf.count("domain-insecure:"))
        server_block = conf.split("remote-control:")[0]
        self.assertIn('    domain-insecure: "fritz.box"\n', server_block)
        self.assertEqual(2, conf.count("stub-zone:"))

    def test_domain_insecure_is_omitted_without_dnssec(self):
        self._write([
            {"name": "fritz.box", "addr": "192.168.178.1", "domain_insecure": True},
        ])
        self._set_dnssec(False)
        conf = self._generate()

        self.assertNotIn("domain-insecure:", conf)
        self.assertIn("stub-zone:", conf)

    def test_list_reports_flag_and_availability(self):
        for enabled in (True, False):
            self._set_dnssec(enabled)
            zone = unbound_app.api_stub_zones_list()[0]
            self.assertFalse(zone["domain_insecure"])
            self.assertEqual(enabled, zone["domain_insecure_available"])

    def test_update_sets_flag(self):
        self.assertEqual("updated", self._patch_zone(True)["status"])
        self.assertIn('domain-insecure: "fritz.box"', self.conf.read_text())

    def test_update_is_rejected_without_dnssec(self):
        self._set_dnssec(False)
        self.assertEqual(400, self._patch_zone(True)[1])
        self.assertNotIn("domain_insecure", self.zones_file.read_text())

    def test_update_restores_previous_setting_when_reload_fails(self):
        result = self._patch_zone(True, (("failed", False), ("ok", True)))
        self.assertEqual(500, result[1])
        self.assertNotIn("domain_insecure", self.zones_file.read_text())
        self.assertNotIn("domain-insecure:", self.conf.read_text())

    def test_backup_preserves_flag_and_requires_boolean(self):
        data = _valid_backup()
        backup, errors = unbound_app.validate_settings_backup(data)
        self.assertEqual([], errors)
        self.assertFalse(backup["stub_zones"][0]["domain_insecure"])

        data["stub_zones"][0]["domain_insecure"] = True
        backup, errors = unbound_app.validate_settings_backup(data)
        self.assertEqual([], errors)
        self.assertTrue(backup["stub_zones"][0]["domain_insecure"])

        data["stub_zones"][0]["domain_insecure"] = "yes"
        backup, errors = unbound_app.validate_settings_backup(data)
        self.assertIsNone(backup)
        self.assertTrue(any("domain_insecure" in error for error in errors))


class BlocklistParserTests(unittest.TestCase):
    def test_parses_oisd_plain_domain_format(self):
        domains = unbound_app.blocklist_parser.parse_domains([
            "# Syntax: Domains (wildcards) without *.",
            "0--foodwarez.da.ru",
            "example.com",
            "subdomain.example.net",
        ])

        self.assertEqual(
            {"0--foodwarez.da.ru", "example.com", "subdomain.example.net"},
            domains,
        )

    def test_parses_hosts_wildcard_and_adblock_formats(self):
        domains = unbound_app.blocklist_parser.parse_domains([
            "0.0.0.0 ads.example.com tracker.example.net # comment",
            "127.0.0.1 telemetry.example.org",
            "*.wildcard.example.com",
            "||adblock.example.com^",
            "||modified.example.com^$third-party",
            "||excepted.example.com^",
            "@@||excepted.example.com^",
            "||disabled.example.com^",
            "||disabled.example.com^$badfilter",
        ])

        self.assertEqual(
            {
                "ads.example.com",
                "tracker.example.net",
                "telemetry.example.org",
                "wildcard.example.com",
                "adblock.example.com",
                "modified.example.com",
            },
            domains,
        )

    def test_rejects_allow_rules_ips_and_invalid_domains(self):
        domains = unbound_app.blocklist_parser.parse_domains([
            "@@||allowed.example.com^",
            "192.0.2.1",
            "invalid_domain.example",
            'example.com\" always_refuse',
            "not-a-domain",
        ])

        self.assertEqual(set(), domains)

    def test_renders_sorted_unbound_rules(self):
        content = unbound_app.blocklist_parser.render_unbound_config({
            "z.example",
            "a.example",
        })

        self.assertEqual(
            'local-zone: "a.example." always_refuse\n'
            'local-zone: "z.example." always_refuse\n',
            content,
        )

    def test_rejects_lists_over_the_domain_limit(self):
        with self.assertRaisesRegex(ValueError, "domain limit"):
            unbound_app.blocklist_parser.parse_domains(
                ["one.example", "two.example"],
                max_domains=1,
            )

    def test_streams_parsed_domains_to_a_sorted_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "domains"
            count = unbound_app.blocklist_parser.parse_to_file(
                [
                    "z.example\n",
                    "a.example\n",
                    "z.example\n",
                    "||excepted.example^\n",
                    "@@||excepted.example^\n",
                ],
                str(output),
                max_domains=10,
            )

            self.assertEqual(2, count)
            self.assertEqual("a.example\nz.example\n", output.read_text())

    def test_source_limit_counts_unique_domains(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "domains"
            count = unbound_app.blocklist_parser.parse_to_file(
                ["same.example\n", "same.example\n", "same.example\n"],
                str(output),
                max_domains=1,
            )

            self.assertEqual(1, count)
            self.assertEqual("same.example\n", output.read_text())

    def test_streams_deduplicated_config_with_whitelist_and_total_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            domains = root / "domains"
            output = root / "blocklist.conf"
            domains.write_text("z.example\na.example\nz.example\n")

            count = unbound_app.blocklist_parser.compile_config(
                str(domains),
                ["a.example"],
                str(output),
                max_domains=2,
            )

            self.assertEqual(1, count)
            self.assertEqual(
                'local-zone: "z.example." always_refuse\n',
                output.read_text(),
            )

            with self.assertRaisesRegex(ValueError, "combined blocklists"):
                unbound_app.blocklist_parser.compile_config(
                    str(domains),
                    [],
                    str(output),
                    max_domains=1,
                )


class BlocklistRefreshTests(unittest.TestCase):
    def _path_patches(self, root):
        return [
            patch.object(unbound_app, "BLOCKLISTS_FILE", str(root / "blocklists.json")),
            patch.object(
                unbound_app, "BLOCKLIST_STATUS_FILE", str(root / "blocklist_status.json")
            ),
            patch.object(unbound_app, "BLOCKLIST_CONF", str(root / "blocklist.conf")),
            patch.object(unbound_app, "WHITELIST_FILE", str(root / "whitelist.json")),
        ]

    @staticmethod
    def _download(content):
        def download(_url, output_path, _max_bytes):
            Path(output_path).write_text(content)
            return None

        return download

    def test_selects_default_and_expert_limits(self):
        parser = unbound_app.blocklist_parser

        self.assertEqual(
            (
                parser.DEFAULT_MAX_BYTES,
                parser.DEFAULT_MAX_DOMAINS,
                parser.DEFAULT_MAX_AGGREGATE_BYTES,
            ),
            unbound_app._blocklist_limits({}),
        )
        self.assertEqual(
            (
                parser.EXPERT_MAX_BYTES,
                parser.EXPERT_MAX_DOMAINS,
                parser.EXPERT_MAX_AGGREGATE_BYTES,
            ),
            unbound_app._blocklist_limits({"allow_large_blocklists": True}),
        )

    def test_download_enforces_selected_size_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "download"
            with patch.object(
                unbound_app.subprocess,
                "run",
                return_value=types.SimpleNamespace(returncode=0, stderr=b""),
            ) as run_curl:
                error = unbound_app._download_blocklist(
                    "https://example.com/domains",
                    str(output),
                    12345,
                )

            self.assertIsNone(error)
            curl_args = run_curl.call_args.args[0]
            self.assertEqual("12345", curl_args[curl_args.index("--max-filesize") + 1])

    def test_download_failure_without_stderr_is_not_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "download"
            with patch.object(
                unbound_app.subprocess,
                "run",
                return_value=types.SimpleNamespace(returncode=23, stderr=b""),
            ):
                error = unbound_app._download_blocklist(
                    "https://example.com/domains",
                    str(output),
                    12345,
                )

            self.assertEqual("curl exited with status 23", error)

    def test_refresh_applies_plain_domain_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blocklists.json").write_text('["https://example.com/domains"]')
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app,
                    "_download_blocklist",
                    side_effect=self._download(
                        "# OISD-style list\nads.example\ntracker.example\n"
                    ),
                ),
                patch.object(
                    unbound_app, "run_unbound_control", return_value=("ok", True)
                ) as reload_unbound,
            ):
                result = unbound_app._do_blocklist_refresh()

            self.assertEqual("refreshed", result["status"], result)
            self.assertEqual(2, result["domains_blocked"])
            self.assertEqual(
                'local-zone: "ads.example." always_refuse\n'
                'local-zone: "tracker.example." always_refuse\n',
                (root / "blocklist.conf").read_text(),
            )
            reload_unbound.assert_called_once()

    def test_refresh_keeps_existing_rules_when_no_source_parses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blocklists.json").write_text('["https://example.com/unsupported"]')
            (root / "blocklist.conf").write_text(
                'local-zone: "existing.example." always_refuse\n'
            )
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app,
                    "_download_blocklist",
                    side_effect=self._download("unsupported content\n"),
                ),
                patch.object(unbound_app, "run_unbound_control") as reload_unbound,
            ):
                result = unbound_app._do_blocklist_refresh()

            self.assertEqual("error", result["status"], result)
            self.assertIn("existing rules were kept", result["error"])
            self.assertEqual(
                'local-zone: "existing.example." always_refuse\n',
                (root / "blocklist.conf").read_text(),
            )
            reload_unbound.assert_not_called()

    def test_refresh_keeps_existing_rules_when_aggregate_limit_is_exceeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blocklists.json").write_text('["https://example.com/domains"]')
            (root / "blocklist.conf").write_text(
                'local-zone: "existing.example." always_refuse\n'
            )
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app,
                    "_download_blocklist",
                    side_effect=self._download("new.example\n"),
                ),
                patch.object(
                    unbound_app,
                    "_blocklist_limits",
                    return_value=(1024, 10, 1),
                ),
                patch.object(unbound_app, "run_unbound_control") as reload_unbound,
            ):
                result = unbound_app._do_blocklist_refresh()

            self.assertEqual("error", result["status"], result)
            self.assertIn("temporary-data limit", result["errors"][0]["error"])
            self.assertEqual(
                'local-zone: "existing.example." always_refuse\n',
                (root / "blocklist.conf").read_text(),
            )
            reload_unbound.assert_not_called()

    def test_refresh_restores_rules_when_unbound_reload_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blocklists.json").write_text('["https://example.com/domains"]')
            (root / "blocklist.conf").write_text(
                'local-zone: "existing.example." always_refuse\n'
            )
            (root / "blocklist_status.json").write_text(
                '{"https://example.com/old": {"domains": 1}}'
            )
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app,
                    "_download_blocklist",
                    side_effect=self._download("new.example\n"),
                ),
                patch.object(
                    unbound_app,
                    "run_unbound_control",
                    side_effect=[("reload failed", False), ("restored", True)],
                ) as reload_unbound,
            ):
                result = unbound_app._do_blocklist_refresh()

            self.assertEqual("error", result["status"], result)
            self.assertIn("existing rules were restored", result["error"])
            self.assertEqual(
                'local-zone: "existing.example." always_refuse\n',
                (root / "blocklist.conf").read_text(),
            )
            self.assertEqual(
                {"https://example.com/old": {"domains": 1}},
                json.loads((root / "blocklist_status.json").read_text()),
            )
            self.assertEqual(2, reload_unbound.call_count)


class BackupImportTests(unittest.TestCase):
    def _path_patches(self, root):
        return [
            patch.object(unbound_app.config_gen, "CONFIG_FILE", str(root / "config.json")),
            patch.object(
                unbound_app.config_gen, "UNBOUND_CONF", str(root / "unbound-generated.conf")
            ),
            patch.object(unbound_app, "BLOCKLISTS_FILE", str(root / "blocklists.json")),
            patch.object(
                unbound_app, "BLOCKLIST_STATUS_FILE", str(root / "blocklist_status.json")
            ),
            patch.object(unbound_app, "BLOCKLIST_CONF", str(root / "blocklist.conf")),
            patch.object(unbound_app, "WHITELIST_FILE", str(root / "whitelist.json")),
            patch.object(
                unbound_app, "LOCAL_RECORDS_FILE", str(root / "local_records.json")
            ),
            patch.object(
                unbound_app, "LOCAL_RECORDS_CONF", str(root / "local_records.conf")
            ),
            patch.object(unbound_app, "STUB_ZONES_FILE", str(root / "stub_zones.json")),
            patch.object(
                unbound_app, "OVERLAY_WARNING_FILE", str(root / "overlay_warning.txt")
            ),
            patch.object(
                unbound_app,
                "SETTINGS_BACKUP_FILES",
                {
                    "unbound.conf": str(root / "unbound.conf"),
                    "unbound-overlay.conf": str(root / "unbound-overlay.conf"),
                    "unbound-extra.conf": str(root / "unbound-extra.conf"),
                },
            ),
        ]

    def test_import_writes_validated_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app.request, "get_json", return_value=_valid_backup(), create=True
                ),
                patch.object(
                    unbound_app.config_gen,
                    "apply_config",
                    return_value={"ok": True, "restart_required": False},
                ) as apply_config,
            ):
                response = unbound_app.api_settings_import()

            self.assertTrue(response["ok"])
            self.assertEqual(
                ["https://example.com/hosts"],
                json.loads((root / "blocklists.json").read_text()),
            )
            self.assertTrue((root / "unbound-overlay.conf").exists())
            self.assertTrue(response["blocklist_refresh_required"])
            apply_config.assert_called_once()

    def test_import_restores_previous_files_when_apply_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blocklists.json").write_text('["old.example"]\n')
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app.request, "get_json", return_value=_valid_backup(), create=True
                ),
                patch.object(
                    unbound_app.config_gen,
                    "apply_config",
                    return_value={"ok": False, "message": "invalid config"},
                ),
                patch.object(
                    unbound_app.config_gen,
                    "_reload_unbound",
                    return_value=(True, ""),
                ),
            ):
                response, status = unbound_app.api_settings_import()

            self.assertEqual(400, status)
            self.assertFalse(response["ok"])
            self.assertEqual(
                ["old.example"], json.loads((root / "blocklists.json").read_text())
            )

    def test_importing_no_blocklists_clears_compiled_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blocklist.conf").write_text(
                'local-zone: "old.example." always_refuse\n'
            )
            backup = _valid_backup()
            backup["blocklists"] = []
            patches = self._path_patches(root)
            for item in patches:
                item.start()
            self.addCleanup(lambda: [item.stop() for item in reversed(patches)])

            with (
                patch.object(
                    unbound_app.request, "get_json", return_value=backup, create=True
                ),
                patch.object(
                    unbound_app.config_gen,
                    "apply_config",
                    return_value={"ok": True, "restart_required": False},
                ),
            ):
                response = unbound_app.api_settings_import()

            self.assertTrue(response["ok"])
            self.assertFalse(response["blocklist_refresh_required"])
            self.assertEqual("", (root / "blocklist.conf").read_text())


class ConfigReloadTests(unittest.TestCase):
    def test_reload_failure_restores_previous_config(self):
        config_gen = unbound_app.config_gen
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file = root / "config.json"
            unbound_conf = root / "unbound.conf"
            old_config = {
                key: schema["default"]
                for key, schema in config_gen.CONFIG_SCHEMA.items()
            }
            new_config = dict(old_config, verbosity=2)
            config_file.write_text(json.dumps(old_config))
            unbound_conf.write_text("old config\n")

            def write_new_config(_config):
                unbound_conf.write_text("new config\n")
                return True, ""

            with (
                patch.object(config_gen, "CONFIG_FILE", str(config_file)),
                patch.object(config_gen, "UNBOUND_CONF", str(unbound_conf)),
                patch.object(config_gen, "BLOCKLIST_CONF", str(root / "blocklist.conf")),
                patch.object(
                    config_gen, "LOCAL_RECORDS_CONF", str(root / "local_records.conf")
                ),
                patch.object(config_gen, "write_and_validate", side_effect=write_new_config),
                patch.object(
                    config_gen,
                    "_reload_unbound",
                    side_effect=[(False, "control unavailable"), (True, "ok")],
                ),
            ):
                result = config_gen.apply_config(new_config)

            self.assertFalse(result["ok"])
            self.assertEqual("old config\n", unbound_conf.read_text())
            self.assertEqual(old_config, json.loads(config_file.read_text()))


if __name__ == "__main__":
    unittest.main()
