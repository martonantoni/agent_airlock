from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import airlock_config as c
import docs_proxy as d
import inference_proxy as i
import agent_airlock as app

class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "app"
        self.home = Path(temp.name) / "home"
        self.root.mkdir()
        self.home.mkdir()
        self.old = self.home / "QwenExchange"
        self.projects = {"vm": "QwenDev", "projects": {
            "Game": {"host": r"E:\projects\Game", "guest": r"C:\projects\Game",
                     "exclude": [".git", "build/", "*.obj"]}}}
        self.old_prefs = {
            "theme": "light", "proxy_autostart": False,
            "documentation": {"hosts": ["cmake.org"], "rate": 3,
                              "request_kib": 4, "response_kib": 256,
                              "learn_enabled": False, "web_enabled": True}}
    def legacy(self, with_data=True):
        c.save_json(self.root / "qwen_exchange.json", {**self.projects, "show_worker_console": True})
        c.save_json(self.old / "console_settings.json", self.old_prefs)
        if with_data:
            c.save_json(self.old / "state" / "hash.json", {"foo.cpp": "abc"})
            backup = self.old / "backups" / "apply-test" / "foo.cpp"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(b"backup source file")
    def init(self):
        return c.initialize(self.root, self.home)
    def test_migrates_all_values_and_keeps_originals(self):
        self.legacy()
        before = {p: p.read_bytes() for root in (self.root,self.home)
                  for p in root.rglob("*") if p.is_file()}
        projects, settings, gateways = self.init()
        self.assertEqual(projects,self.projects)
        self.assertEqual(settings,{"theme":"light","proxy_autostart":False,"show_worker_console":True,
                                   "documentation_autostart":{"learn":False,"web":True}})
        self.assertEqual(gateways["network"],c.DEFAULT_NETWORK)
        self.assertEqual(gateways["documentation"],{"hosts":["cmake.org"],"rate":3,
                                                     "request_kib":4,"response_kib":256})
        self.assertEqual(c.load_projects(self.root/"config/projects.json"),projects)
        self.assertEqual(c.load_settings(self.root/"config/settings.json"),settings)
        self.assertEqual(c.load_gateways(self.root/"config/gateways.json"),gateways)
        for name in ("state/hash.json","backups/apply-test/foo.cpp"):
            self.assertEqual((self.root/"data"/name).read_bytes(),(self.old/name).read_bytes())
        for path, content in before.items():
            self.assertEqual(path.read_bytes(),content)

    def test_migration_is_one_time_and_never_resyncs_legacy(self):
        self.legacy()
        p,s,g=self.init()
        s["theme"]="dark"
        g["documentation"]["hosts"]=["en.cppreference.com"]
        g["network"]["model"]="another-model:latest"
        c.save_settings(s,self.root/"config/settings.json")
        c.save_gateways(g,self.root/"config/gateways.json")
        c.save_json(self.old/"state/hash.json", {"foo.cpp":"old changed"})
        c.save_json(self.root/"data/state/hash.json", {"foo.cpp":"new change"})
        self.assertEqual(self.init(),(p,s,g))
        self.assertEqual(c.read_json(self.root/"data/state/hash.json"),{"foo.cpp":"new change"})
        self.assertEqual(c.read_json(self.root/"data/migration-v1.json")["state"],"copied")

    def test_existing_portable_config_and_state_win(self):
        self.legacy()
        other={**self.projects, "vm":"Existing"}
        c.save_json(self.root/"config/projects.json",other)
        c.save_json(self.root/"data/state/hash.json", {"x":"existing"})
        p,s,g=self.init()
        self.assertEqual(p,other)
        self.assertEqual(c.read_json(self.root/"data/state/hash.json"),{"x":"existing"})
        self.assertEqual(c.read_json(self.root/"data/migration-v1.json")["state"],"existing destination kept")
        self.assertTrue((self.old/"state/hash.json").exists())

    def test_fresh_install_does_not_import_other_installation(self):
        self.legacy()
        (self.root/"qwen_exchange.json").unlink()
        c.save_json(self.root/"config/projects.json", self.projects)
        p,s,g=self.init()
        self.assertEqual(s,c.DEFAULT_SETTINGS)
        self.assertEqual(g["documentation"],c.validate_documentation(c.DEFAULT_DOCS))
        self.assertFalse((self.root/"data/state/hash.json").exists())

    def test_invalid_legacy_data_does_not_write_config(self):
        self.legacy()
        self.old_prefs["documentation"]["hosts"]=["localhost"]
        c.save_json(self.old/"console_settings.json",self.old_prefs)
        with self.assertRaises(ValueError):
            self.init()
        self.assertFalse((self.root/"config/projects.json").exists())
        self.assertFalse((self.root/"data").exists())

    def test_interrupted_data_copy_preserves_source_and_can_retry(self):
        self.legacy()
        original=c.copy_tree_checked
        def fail(source,dest):
            if source.name=="backups":
                dest.mkdir()
                (dest/"partial").write_bytes(b"partial")
                raise OSError("disk full")
            return original(source,dest)
        with patch.object(c,"copy_tree_checked",side_effect=fail):
            with self.assertRaises(OSError):
                self.init()
        self.assertFalse((self.root/"data/backups").exists())
        self.assertFalse((self.root/"data/migration-v1.json").exists())
        self.assertTrue((self.old/"backups/apply-test/foo.cpp").exists())
        self.init()
        self.assertEqual((self.root/"data/backups/apply-test/foo.cpp").read_bytes(),b"backup source file")

    def test_missing_after_migration_fails_closed(self):
        self.legacy()
        self.init()
        (self.root/"config/gateways.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.init()

    def test_network_rejects_bad_addresses_ports_models(self):
        for changes in ({"host_ip":"0.0.0.0"}, {"host_ip":"127.0.0.1"},
                        {"host_ip":"8.8.8.8"}, {"host_ip":"169.254.1.1"},
                        {"guest_ip":"localhost"}, {"guest_ip":c.DEFAULT_NETWORK["host_ip"]},
                        {"inference_port":c.DEFAULT_NETWORK["learn_port"]},
                        {"ollama_port":True}, {"learn_port":65536}, {"web_port":0},
                        {"model":"*"}, {"upstream_host":"192.168.1.1"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                c.validate_network({**c.DEFAULT_NETWORK,**changes})
        valid={**c.DEFAULT_NETWORK,"host_ip":"192.168.50.1","guest_ip":"192.168.50.2","model":"different:7b"}
        self.assertEqual(c.validate_network(valid),valid)

    def test_gateways_reject_missing_and_invalid_documentation(self):
        raw={"network":deepcopy(c.DEFAULT_NETWORK),"documentation":deepcopy(c.DEFAULT_DOCS)}
        raw["documentation"].pop("hosts")
        with self.assertRaises(ValueError):c.validate_gateways(raw)
        raw["documentation"]["hosts"]=["127.0.0.1"]
        with self.assertRaises(ValueError):c.validate_gateways(raw)

    def test_duplicate_json_keys_rejected(self):
        path=self.root/"invalid.json";path.write_text('{"host":"one","host":"two"}')
        with self.assertRaises(ValueError):c.read_json(path)

    def test_inference_config_snapshot_is_applied(self):
        n={**c.DEFAULT_NETWORK,"host_ip":"192.168.77.1","guest_ip":"192.168.77.2",
           "inference_port":12435,"ollama_port":12434,"model":"other-model:7b"}
        with patch.multiple(i,BIND=i.BIND,CLIENT=i.CLIENT,PORT=i.PORT,MODEL=i.MODEL,
                            UPSTREAM_PORT=i.UPSTREAM_PORT,MANAGED=i.MANAGED),patch.object(i,"run_server") as run:
            i.main(["--managed","--network",json.dumps(n)])
            run.assert_called_once_with(True)
            self.assertEqual((i.BIND,i.CLIENT,i.PORT,i.MODEL,i.UPSTREAM_PORT),
                             (n["host_ip"],n["guest_ip"],12435,"other-model:7b",12434))
            self.assertEqual(i.UPSTREAM,"127.0.0.1")

    def test_docs_config_snapshot_is_applied(self):
        n={**c.DEFAULT_NETWORK,"host_ip":"192.168.77.1","guest_ip":"192.168.77.2","web_port":12437}
        with patch.object(d,"MANAGED",False),patch.object(d.threading.Thread,"start"),patch.object(d,"Gateway") as gateway,patch.object(d,"emit"):
            d.main(["--managed","--service","web","--settings",json.dumps(c.DEFAULT_DOCS),
                    "--network",json.dumps(n)])
            gateway.assert_called_once_with(("192.168.77.1",12437),"web",
                                             c.validate_documentation(c.DEFAULT_DOCS),client="192.168.77.2")
    def test_project_must_not_include_portable_config_and_data(self):
        for path in (self.root,self.root.parent,self.root/"data"/"backups",self.root/"config"):
            with self.subTest(path=path),self.assertRaises(ValueError):
                app.ensure_separate_project(path,self.root)
        app.ensure_separate_project(self.root.parent/"separate-project",self.root)

    def test_gateway_invalid_config_never_binds(self):
        n={**c.DEFAULT_NETWORK,"host_ip":"0.0.0.0"}
        with patch.object(i,"MANAGED",False),patch.object(i,"run_server") as run,patch.object(i,"emit") as emit:
            i.main(["--managed","--network",json.dumps(n)])
            run.assert_not_called();emit.assert_called_once_with("config_failed")
        with patch.object(d,"MANAGED",False),patch.object(d,"Gateway") as gateway,patch.object(d,"emit") as emit:
            d.main(["--managed","--service","web","--settings",json.dumps(c.DEFAULT_DOCS),
                    "--network",json.dumps(n)])
            gateway.assert_not_called();emit.assert_called_once_with("config_failed")
