"""Host-only VM lifecycle controls and configurable non-elevated runtime launchers."""
from copy import deepcopy
import os
from pathlib import Path
import shutil
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from airlock_config import ROOT, read_json, save_json

RUNTIMES = ROOT / "config" / "runtimes.json"
DEFAULT_RUNTIMES = {
    "Strata": {"command": ["strata", "launch"]},
    "Ollama": {"command": ["ollama.exe", "serve"]},
    "llama.cpp": {"command": []},
}

def load_runtimes(path=RUNTIMES):
    raw = read_json(path) if path.exists() else deepcopy(DEFAULT_RUNTIMES)
    if not isinstance(raw, dict) or set(raw) != set(DEFAULT_RUNTIMES):
        raise ValueError("runtimes.json must define Strata, Ollama and llama.cpp")
    for name, profile in raw.items():
        if not isinstance(profile, dict) or set(profile) - {"command", "cwd"}:
            raise ValueError(f"{name}: expected command and optional cwd")
        command = profile.get("command")
        if not isinstance(command, list) or any(not isinstance(x, str) or not x or "\0" in x for x in command):
            raise ValueError(f"{name}: command must be an array of non-empty strings")
        if "cwd" in profile and (not isinstance(profile["cwd"], str) or not profile["cwd"] or "\0" in profile["cwd"]):
            raise ValueError(f"{name}: cwd must be a non-empty path")
    return raw

def runtime_command(profile):
    command = [os.path.expandvars(x) for x in profile["command"]]
    if not command:
        raise ValueError("Configure this runtime's command first")
    exe = shutil.which(os.path.expanduser(command[0]))
    # v0.8 generated "strata.exe" even for installations using strata.cmd.
    if exe is None and command[0].lower() == "strata.exe":
        exe = shutil.which("strata")
    if exe is None or Path(exe).suffix.lower() not in (".exe", ".cmd", ".bat"):
        raise ValueError(f"Cannot find Windows launcher: {command[0]}. "
                         "Configure the full .exe, .cmd or .bat path.")
    command[0] = os.path.abspath(exe)
    cwd = profile.get("cwd")
    if cwd:
        cwd = os.path.expanduser(os.path.expandvars(cwd))
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise ValueError("Runtime cwd must be an existing absolute directory")
    return command, cwd

def launch_runtime(name, profile, ollama_port):
    command, cwd = runtime_command(profile)
    env = os.environ.copy()
    if name == "Ollama":
        env["OLLAMA_HOST"] = f"127.0.0.1:{ollama_port}"
    # Batch files require cmd.exe. Quote each argument for its parser and
    # reject expansion/control characters rather than treating config as code.
    options = {}
    if Path(command[0]).suffix.lower() in (".cmd", ".bat"):
        if any(any(c in arg for c in '"%!^&|<>\r\n\0') for arg in command):
            raise ValueError("Batch launcher paths and arguments must not contain "
                             "CMD expansion/control characters or double quotes.")
        system_root = env.get("SYSTEMROOT")
        if not system_root:
            raise ValueError("Cannot locate cmd.exe: SystemRoot is not set")
        cmd_exe = os.path.join(system_root, "System32", "cmd.exe")
        quoted = " ".join(f'"{arg}"' for arg in command)
        command = f'"{cmd_exe}" /d /v:off /s /c "{quoted}"'
        options["executable"] = cmd_exe
    # An independent normal-user console allows interactive setup and Ctrl+C.
    # Native executables still launch directly, with no shell or elevation.
    return subprocess.Popen(command, cwd=cwd, env=env, shell=False,
                            close_fds=True, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                            **options)

def vm_actions(state):
    return {"vm_start": state in ("Off", "Saved", "Paused"),
            "vm_pause": state == "Running",
            "vm_save": state in ("Running", "Paused"),
            "vm_status": True}

class ControlPanel:
    def __init__(self, win, frame, worker, vm_name, set_busy, is_busy, ollama_port):
        self.win, self.worker, self.vm_name = win, worker, vm_name
        self.set_busy, self.is_busy, self.ollama_port = set_busy, is_busy, ollama_port
        self.state = None
        self.processes = {}
        self.vm_status = tk.StringVar()
        self.vm_title = tk.StringVar()
        self.vm_message = tk.StringVar()
        self.runtime_status = {}
        self.runtime_buttons = {}
        header = ttk.Frame(frame, padding=(15, 12))
        header.pack(fill="x")
        ttk.Label(header, text="Host controls", font=("Segoe UI", 16, "bold")).pack(side="left")
        vm = ttk.LabelFrame(frame, text="Development VM", padding=14)
        vm.pack(fill="x", padx=15, pady=(0, 12))
        ttk.Label(vm, textvariable=self.vm_title, style="Status.TLabel").pack(anchor="w")
        ttk.Label(vm, textvariable=self.vm_status).pack(anchor="w", pady=(5, 8))
        bar = ttk.Frame(vm)
        bar.pack(fill="x")
        self.vm_buttons = {}
        for op, label in (("vm_start", "Start / Resume"), ("vm_save", "Save (release RAM)"),
                          ("vm_pause", "Pause"), ("vm_status", "Refresh")):
            button = ttk.Button(bar, text=label, command=lambda op=op: self.vm_operation(op))
            button.pack(side="left", padx=(0, 6))
            self.vm_buttons[op] = button
        ttk.Label(vm, textvariable=self.vm_message, wraplength=680, style="Muted.TLabel").pack(anchor="w", pady=(8, 0))

        runtime = ttk.LabelFrame(frame, text="Local inference runtimes", padding=14)
        runtime.pack(fill="x", padx=15)
        ttk.Button(runtime, text="Edit runtime commands", command=self.edit_config).grid(row=0, column=2, sticky="e")
        for i, name in enumerate(DEFAULT_RUNTIMES, start=1):
            ttk.Label(runtime, text=name, style="Status.TLabel").grid(row=i, column=0, sticky="w", pady=6)
            self.runtime_status[name] = tk.StringVar(value="Not launched by Airlock")
            ttk.Label(runtime, textvariable=self.runtime_status[name]).grid(row=i, column=1, sticky="w", padx=14)
            button = ttk.Button(runtime, text="Start", command=lambda name=name: self.start_runtime(name))
            button.grid(row=i, column=2, sticky="e")
            self.runtime_buttons[name] = button
        runtime.columnconfigure(1, weight=1)
        ttk.Label(runtime, text="Starts a separate host console. Stop the runtime there (Ctrl+C or its own exit command). "
                  "Keep servers on loopback; launching does not change gateway routing.",
                  wraplength=680, style="Muted.TLabel").grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.reset_vm()
        self.timer = self.win.after(1000, self.poll_runtimes)

    def reset_vm(self):
        self.state = None
        self.vm_title.set(self.vm_name())
        self.vm_status.set("State not checked")
        self.vm_message.set("Refresh to connect to the Hyper-V worker. Save releases RAM; Pause keeps it allocated.")
        self.update_buttons()

    def update_buttons(self):
        for op, button in self.vm_buttons.items():
            button.configure(state="normal" if not self.is_busy() and vm_actions(self.state)[op] else "disabled")

    def on_tab(self):
        # Never trigger UAC merely by selecting a tab. Reuse an already connected worker.
        if self.worker.pipe is not None and not self.is_busy():
            self.vm_operation("vm_status")

    def vm_operation(self, op):
        if self.is_busy() or not vm_actions(self.state).get(op):
            return
        vm = self.vm_name()
        if op == "vm_save" and not messagebox.askyesno("Save VM", f"Save {vm} to disk and release its RAM? "
                "Any running guest tasks will be suspended until the VM is restored.", parent=self.win):
            return
        self.set_busy(True)
        self.vm_message.set("Working… First connection may request UAC. Saving/restoring can take a while.")
        def run():
            try:
                result = self.worker.vm_control(vm, op)
            except Exception as exc:
                error = str(exc)
                self.win.after(0, lambda: self.vm_done(None, error))
            else:
                self.win.after(0, lambda: self.vm_done(result, None))
        threading.Thread(target=run, daemon=True).start()

    def vm_done(self, result, error):
        if error is not None:
            self.state = None
            self.vm_status.set("State unknown")
            self.vm_message.set(error)
        else:
            self.state, memory = result
            self.vm_status.set(f"{self.state}   |   Assigned RAM: {memory / 1024**3:.2f} GB")
            self.vm_message.set("Save releases RAM; Pause keeps it allocated.")
        self.set_busy(False)

    def edit_config(self):
        try:
            if not RUNTIMES.exists():
                save_json(RUNTIMES, DEFAULT_RUNTIMES)
            os.startfile(str(RUNTIMES))
        except (OSError, ValueError) as exc:
            messagebox.showerror("Runtime commands", str(exc), parent=self.win)

    def start_runtime(self, name):
        self.poll_one(name)
        if name in self.processes:
            return
        try:
            self.processes[name] = launch_runtime(name, load_runtimes()[name], self.ollama_port)
        except (OSError, ValueError) as exc:
            messagebox.showerror(name, str(exc), parent=self.win)
        self.poll_one(name)

    def poll_one(self, name):
        proc = self.processes.get(name)
        if proc is None:
            return
        code = proc.poll()
        if code is None:
            self.runtime_status[name].set(f"Launcher running (PID {proc.pid})")
            self.runtime_buttons[name].configure(state="disabled")
        else:
            self.runtime_status[name].set(f"Launcher exited ({code}); check console/server")
            self.runtime_buttons[name].configure(state="normal")
            del self.processes[name]

    def poll_runtimes(self):
        for name in list(self.processes):
            self.poll_one(name)
        self.timer = self.win.after(1000, self.poll_runtimes)

    def close(self):
        self.win.after_cancel(self.timer)
        # Runtime consoles intentionally outlive the GUI.
