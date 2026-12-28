"""Portable configuration, validation and non-destructive legacy migration."""
from copy import deepcopy
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import socket
import stat
import tempfile

ROOT = Path(__file__).resolve().parent
PROJECTS = ROOT / "config" / "projects.json"
SETTINGS = ROOT / "config" / "settings.json"
GATEWAYS = ROOT / "config" / "gateways.json"
STATE = ROOT / "data" / "state"
BACKUPS = ROOT / "data" / "backups"

DEFAULT_NETWORK = {
    "host_ip": "10.77.77.1",
    "guest_ip": "10.77.77.2",
    "inference_port": 11435,
    "learn_port": 11436,
    "web_port": 11437,
    "ollama_port": 11434,
    "model": "qwen3.6:35b",
}
UPSTREAM = "127.0.0.1"  # Not configurable: inference must stay on the host loopback.
PRIVATE_NETS = tuple(ipaddress.IPv4Network(n) for n in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
DEFAULT_HOSTS = ["cppreference.com", "en.cppreference.com", "www.cppreference.com",
                 "learn.microsoft.com", "cmake.org"]
DEFAULT_DOCS = {"hosts": DEFAULT_HOSTS, "rate": 10, "request_kib": 8, "response_kib": 512}
DEFAULT_SETTINGS = {
    "theme": "dark",
    "proxy_autostart": True,
    "show_worker_console": False,
    "documentation_autostart": {"learn": True, "web": True},
}

class Refused(ValueError):
    """Validation failure that can also be returned as an HTTP error."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

def exact_keys(obj, keys, label):
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ValueError(f"{label} must contain exactly: {', '.join(keys)}")

def private_ipv4(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a private IPv4 address")
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be a private IPv4 address") from exc
    if not any(addr in subnet for subnet in PRIVATE_NETS):
        raise ValueError(f"{label} must be an RFC1918 private IPv4 address")
    return str(addr)

def validate_network(raw):
    exact_keys(raw, DEFAULT_NETWORK, "Gateway network")
    result = dict(raw)
    for k in ("host_ip", "guest_ip"):
        result[k] = private_ipv4(raw[k], k)
    if result["host_ip"] == result["guest_ip"]:
        raise ValueError("Host and guest must have different IP addresses")
    ports = [raw[k] for k in ("inference_port", "learn_port", "web_port", "ollama_port")]
    if any(type(p) is not int or not 1024 <= p <= 65535 for p in ports):
        raise ValueError("Gateway/loopback ports must be integers from 1024 to 65535")
    if len(set(ports)) != len(ports):
        raise ValueError("Gateway/loopback ports must be distinct")
    model = raw["model"]
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", model):
        raise ValueError("Model must be one explicit local Ollama model name")
    return result

def hostname(value):
    if not isinstance(value, str) or not value.isascii():
        raise Refused("Host must be an ASCII DNS name")
    value = value.lower()
    if len(value)>253 or "." not in value or value.endswith((".", ".localhost", ".local")):
        raise Refused("Only explicit public DNS hostnames are supported")
    labels = value.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", l) for l in labels):
        raise Refused("Invalid hostname")
    if not re.match(r"[a-z]", labels[-1]):
        raise Refused("IP literals are forbidden")
    try:
        socket.inet_aton(value)
    except OSError:
        return value
    raise Refused("IP literals are forbidden")

def validate_documentation(raw):
    # Also used by legacy migration and existing MCP protocol tests. New files
    # require all these keys explicitly (see validate_gateways).
    if not isinstance(raw, dict):
        raise Refused("Settings must be an object")
    result = DEFAULT_DOCS.copy()
    h = raw.get("hosts", DEFAULT_HOSTS)
    if not isinstance(h, list) or not 1<=len(h)<=50:
        raise Refused("Enter 1-50 exact hostnames")
    result["hosts"] = sorted(set(hostname(v.strip()) if isinstance(v,str) else hostname(v) for v in h))
    for key,lo,hi in (("rate",1,60),("request_kib",1,32),("response_kib",16,2048)):
        value=raw.get(key,DEFAULT_DOCS[key])
        if type(value) is not int or not lo<=value<=hi:
            raise Refused(f"{key} must be {lo}-{hi}")
        result[key]=value
    return result

def validate_gateways(raw):
    exact_keys(raw, ("network", "documentation"), "Gateways config")
    exact_keys(raw["documentation"], DEFAULT_DOCS, "Documentation config")
    return {"network": validate_network(raw["network"]),
            "documentation": validate_documentation(raw["documentation"])}

def validate_preferences(raw):
    exact_keys(raw, DEFAULT_SETTINGS, "Settings config")
    if raw["theme"] not in ("light", "dark"):
        raise ValueError("theme must be light or dark")
    exact_keys(raw["documentation_autostart"], ("learn", "web"), "documentation_autostart")
    if any(type(v) is not bool for v in
           (raw["proxy_autostart"], raw["show_worker_console"], *raw["documentation_autostart"].values())):
        raise ValueError("Autostart and show_worker_console settings must be booleans")
    return deepcopy(raw)

def validate_projects(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("vm"), str) or not raw["vm"].strip():
        raise ValueError("projects.json must specify a VM name")
    projects = raw.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise ValueError("projects.json must contain at least one project")
    for name, project in projects.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(project, dict):
            raise ValueError("Each project must have a name and a profile object")
        for field in ("host", "guest"):
            value = project.get(field)
            if not isinstance(value, str) or not PureWindowsPath(value).is_absolute():
                raise ValueError(f"{name}: {field} must be an absolute Windows path")
        if not re.match(r"^[A-Za-z]:\\[^\\]", project["guest"]):
            raise ValueError(f"{name}: guest must be a local drive path")
        exclusions = project.get("exclude")
        if not isinstance(exclusions, list) or not all(isinstance(x, str) for x in exclusions):
            raise ValueError(f"{name}: exclude must be a list of strings")
    return deepcopy(raw)

def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result

def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")

def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc

def save_json(path, value):
    """Atomic replacement, with no incomplete JSON file if a write fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".airlock-", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            json.dump(value, out, indent=2, ensure_ascii=True, allow_nan=False)
            out.write("\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()

def load_projects(path=PROJECTS):
    return validate_projects(read_json(path))
def load_settings(path=SETTINGS):
    return validate_preferences(read_json(path))
def save_settings(value, path=SETTINGS):
    save_json(path, validate_preferences(value))
def load_gateways(path=GATEWAYS):
    return validate_gateways(read_json(path))
def save_gateways(value, path=GATEWAYS):
    save_json(path, validate_gateways(value))

def existing(path):
    return path.exists() or path.is_symlink()

def no_reparse(path):
    s = path.lstat()
    if stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400):
        raise ValueError(f"Cannot migrate a link/reparse point: {path}")
    return s

def copy_tree_checked(source, dest):
    if not stat.S_ISDIR(no_reparse(source).st_mode):
        raise ValueError(f"Legacy data is not a directory: {source}")
    dest.mkdir()
    for child in source.iterdir():
        mode = no_reparse(child).st_mode
        target = dest / child.name
        if stat.S_ISDIR(mode):
            copy_tree_checked(child, target)
        elif stat.S_ISREG(mode):
            shutil.copy2(child, target)
        else:
            raise ValueError(f"Unsupported migration source: {child}")
    shutil.copystat(source, dest)

def copy_legacy_directory(source, destination):
    """Publish a complete copy only after it succeeds; never replace existing data."""
    if not existing(source):
        return "not present"
    if existing(destination):
        no_reparse(destination)
        if not destination.is_dir():
            raise ValueError(f"Migration destination is not a directory: {destination}")
        return "existing destination kept"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".migration-", dir=destination.parent) as temp:
        staged = Path(temp) / "copy"
        copy_tree_checked(source, staged)
        if existing(destination):
            raise ValueError(f"Migration destination appeared during copy: {destination}")
        staged.rename(destination)
    return "copied"

def initialize(root=ROOT, home=None):
    """First-run setup or upgrade. Original configuration and backups are never removed.

    Only installations with a legacy project file import the legacy home data.
    Existing portable files win. A completed marker avoids importing stale data
    after a later deliberate change or deletion.
    """
    home = Path.home() if home is None else Path(home)
    root = Path(root)
    config, data = root / "config", root / "data"
    projects, prefs, gateways = (config / name for name in
                                 ("projects.json", "settings.json", "gateways.json"))
    legacy_projects = root / "qwen_exchange.json"
    legacy_home = home / "QwenExchange"
    marker = data / "migration-v1.json"
    migrating = existing(legacy_projects) and not existing(marker)

    if not existing(projects) and not migrating:
        raise FileNotFoundError("Copy config/projects.example.json to config/projects.json and edit your VM and project paths first.")
    # Validate all input before writing anything. Local files already supplied
    # by the user take precedence. No silent defaults for malformed files.
    legacy_project_data = None
    if migrating and (not existing(projects) or not existing(prefs)):
        legacy_project_data = validate_projects(read_json(legacy_projects))
    p = load_projects(projects) if existing(projects) else deepcopy(legacy_project_data)
    p.pop("show_worker_console", None)

    old_prefs = {}
    old_docs = {}
    old_settings = legacy_home / "console_settings.json"
    if migrating and (not existing(prefs) or not existing(gateways)) and existing(old_settings):
        old_prefs = read_json(old_settings)
        if not isinstance(old_prefs, dict):
            raise ValueError(f"Legacy preferences must be an object: {old_settings}")
        old_docs = old_prefs.get("documentation", {})
        if not isinstance(old_docs, dict):
            raise ValueError("Legacy documentation settings must be an object")

    if existing(prefs):
        u = load_settings(prefs)
    elif existing(marker):
        raise FileNotFoundError(f"Missing settings after migration: {prefs}")
    else:
        u = deepcopy(DEFAULT_SETTINGS)
        for key in ("theme", "proxy_autostart"):
            if key in old_prefs: u[key] = old_prefs[key]
        if legacy_project_data and "show_worker_console" in legacy_project_data:
            u["show_worker_console"] = legacy_project_data["show_worker_console"]
        for key in ("learn", "web"):
            if key + "_enabled" in old_docs:
                u["documentation_autostart"][key] = old_docs[key+"_enabled"]
        u = validate_preferences(u)
    if existing(gateways):
        g = load_gateways(gateways)
    elif existing(marker):
        raise FileNotFoundError(f"Missing gateways after migration: {gateways}")
    else:
        g = validate_gateways({"network": DEFAULT_NETWORK,
                              "documentation": validate_documentation(old_docs)})

    for path in (config, data):
        if existing(path):
            if not stat.S_ISDIR(no_reparse(path).st_mode):
                raise ValueError(f"Expected directory: {path}")
        else:
            path.mkdir()
    # Reject redirected portable storage before creating or reading baselines.
    for path in (data / "state", data / "backups"):
        if existing(path) and not stat.S_ISDIR(no_reparse(path).st_mode):
            raise ValueError(f"Expected directory: {path}")
    report = {}
    if migrating:
        print("Migrating Agent Airlock data (original files are retained)...", flush=True)
        for name in ("state", "backups"):
            report[name] = copy_legacy_directory(legacy_home / name, data / name)
            print(f"  {name}: {report[name]}", flush=True)

    for path, value in ((projects, p), (prefs, u), (gateways, g)):
        if not existing(path):
            save_json(path, value)
    if migrating:
        save_json(marker, {"legacy_projects": str(legacy_projects), "legacy_data": str(legacy_home), **report})
    # For new installs there is no import. A marker prevents a legacy file
    # accidentally copied into an established portable installation later.
    elif not existing(marker):
        save_json(marker, {"legacy_data": "not imported (new installation)"})
    return p, u, g
