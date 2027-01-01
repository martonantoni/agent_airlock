import base64
import gzip
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import agent_airlock as airlock
import control_ui as control

class Duplex:
    def __init__(self, reply):
        self.incoming, self.outgoing = io.BytesIO(), io.BytesIO()
        airlock.write_frame(self.incoming, reply)
        self.incoming.seek(0)
        self.closed = False
    def read(self, n):
        return self.incoming.read(n)
    def write(self, data):
        return self.outgoing.write(data)
    def close(self):
        self.closed = True

class TestControl(unittest.TestCase):
    def test_vm_status_and_actions_use_fixed_request(self):
        for op in ("vm_status", "vm_start", "vm_pause", "vm_save"):
            worker = airlock.PersistentTransfer()
            pipe = Duplex({"ok": True, "state": "Saved", "memory": 0})
            worker.pipe, worker.vm = pipe, "QwenDev"
            with patch.object(airlock.subprocess, "Popen", side_effect=AssertionError("unexpected launcher")):
                self.assertEqual(worker.vm_control("QwenDev", op), ("Saved", 0))
            pipe.outgoing.seek(0)
            self.assertEqual(airlock.read_frame(pipe.outgoing), {"op": op})

    def test_unsupported_operation_never_connects(self):
        worker = airlock.PersistentTransfer()
        with patch.object(worker, "start_worker") as start:
            with self.assertRaises(ValueError):
                worker.vm_control("QwenDev", "arbitrary_command")
            start.assert_not_called()

    def test_hyperv_error_preserves_connection(self):
        worker = airlock.PersistentTransfer()
        worker.pipe, worker.vm = Duplex({"ok": False, "error": "failed"}), "QwenDev"
        with self.assertRaisesRegex(airlock.TransferError, "failed"):
            worker.vm_control("QwenDev", "vm_save")
        self.assertIsNotNone(worker.pipe)

    def test_bad_reply_aborts_connection(self):
        worker = airlock.PersistentTransfer()
        pipe = Duplex({"ok": True, "state": "Saved", "memory": -1})
        worker.pipe, worker.vm = pipe, "QwenDev"
        with self.assertRaises(ValueError):
            worker.vm_control("QwenDev", "vm_save")
        self.assertTrue(pipe.closed)
        self.assertIsNone(worker.pipe)

    def test_vm_buttons(self):
        for state, expected in ((None, []), ("Off", ["vm_start"]),
                ("Saved", ["vm_start"]), ("Paused", ["vm_start", "vm_save"]),
                ("Running", ["vm_pause", "vm_save"]), ("Saving", [])):
            allowed = control.vm_actions(state)
            self.assertTrue(allowed.pop("vm_status"))
            self.assertEqual({key for key, value in allowed.items() if value}, set(expected))

    def test_worker_bootstrap_roundtrip_and_command_length(self):
        script = ("$vm='QwenDev'\n$pipeName='test'\n$clientSid='S-1-5-21-1'\n" +
            airlock.WORKER_PS.replace("__UNPACK__", airlock.UNPACK_REMOTE)
              .replace("__PACK__", airlock.PACK_REMOTE)
              .replace("__LIMITS__", f"{airlock.MAX_SINGLE},{airlock.MAX_TOTAL},{airlock.MAX_FILES}"))
        encoded = airlock.encode_worker(script)
        self.assertLess(len(encoded), 29000)
        bootstrap = base64.b64decode(encoded).decode("utf-16le")
        payload = re.search(r"FromBase64String\('([^']+)'\)", bootstrap).group(1)
        self.assertEqual(gzip.decompress(base64.b64decode(payload)).decode("utf-8"), script)

    def test_runtime_config_defaults_and_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "runtime.json"
            defaults = control.load_runtimes(path)
            self.assertEqual(defaults, control.DEFAULT_RUNTIMES)
            self.assertFalse(path.exists())
            defaults["Strata"]["command"] = "strata launch"
            path.write_text(json.dumps(defaults))
            with self.assertRaises(ValueError):
                control.load_runtimes(path)

    def test_example_config_matches_defaults(self):
        path = Path(control.__file__).parent / "config" / "runtimes.example.json"
        self.assertTrue(path.is_file())
        self.assertEqual(control.load_runtimes(path), control.DEFAULT_RUNTIMES)

    def test_runtime_launch_uses_argv_and_loopback(self):
        with patch.object(control.shutil, "which", return_value="/test/ollama.exe"), \
             patch.object(control.subprocess, "Popen") as popen:
            control.launch_runtime("Ollama", {"command": ["ollama.exe", "serve"]}, 11434)
            args, kwargs = popen.call_args
            self.assertEqual(args[0], [os.path.abspath("/test/ollama.exe"), "serve"])
            self.assertFalse(kwargs["shell"])
            self.assertTrue(kwargs["close_fds"])
            self.assertEqual(kwargs["env"]["OLLAMA_HOST"], "127.0.0.1:11434")

    def test_unconfigured_and_unsupported_launchers_rejected(self):
        with self.assertRaises(ValueError):
            control.runtime_command({"command": []})
        with patch.object(control.shutil, "which", return_value="/test/strata.ps1"):
            with self.assertRaises(ValueError):
                control.runtime_command({"command": ["strata", "launch"]})

    def test_batch_launchers(self):
        for suffix in (".cmd", ".BAT"):
            with self.subTest(suffix=suffix), \
                 patch.object(control.shutil, "which", return_value=f"/test/Strata Folder/strata{suffix}"), \
                 patch.dict(control.os.environ, {"SYSTEMROOT": "/windows"}), \
                 patch.object(control.subprocess, "Popen") as popen:
                control.launch_runtime("Strata", {"command": ["strata", "launch", "a b"]}, 11434)
                args, kwargs = popen.call_args
                executable = os.path.join("/windows", "System32", "cmd.exe")
                launcher = os.path.abspath(f"/test/Strata Folder/strata{suffix}")
                self.assertEqual(args[0], f'"{executable}" /d /v:off /s /c ""{launcher}" "launch" "a b""')
                self.assertEqual(kwargs["executable"], executable)
                self.assertFalse(kwargs["shell"])
                self.assertTrue(kwargs["close_fds"])

    def test_legacy_strata_exe_falls_back_to_strata(self):
        with patch.object(control.shutil, "which", side_effect=[None, "/test/strata.cmd"]) as which:
            command, cwd = control.runtime_command({"command": ["strata.exe", "launch"]})
        self.assertEqual(command, [os.path.abspath("/test/strata.cmd"), "launch"])
        self.assertIsNone(cwd)
        self.assertEqual([call.args[0] for call in which.call_args_list], ["strata.exe", "strata"])

    def test_batch_control_characters_rejected(self):
        for value in ('a&whoami', '%PATH%extra%', 'a"b', 'a!b', 'a\nb', 'a|b', 'a^b'):
            with self.subTest(value=value), \
                 patch.object(control.shutil, "which", return_value="/test/strata.cmd"), \
                 patch.object(control.subprocess, "Popen") as popen:
                # A literal percent is tested after environment expansion.
                with patch.object(control.os.path, "expandvars", side_effect=lambda x: x):
                    with self.assertRaisesRegex(ValueError, "control characters"):
                        control.launch_runtime("Strata", {"command": ["strata", value]}, 11434)
                popen.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_real_batch_launcher(self):
        with tempfile.TemporaryDirectory(prefix="airlock test ") as directory:
            launcher = Path(directory) / "test launcher.cmd"
            launcher.write_text('@echo off\nif not "%~1"=="hello world" exit /b 9\nexit /b 0\n')
            proc = control.launch_runtime("Strata", {"command": [str(launcher), "hello world"]}, 11434)
            self.assertEqual(proc.wait(timeout=30), 0)

if __name__ == "__main__":
    unittest.main()
