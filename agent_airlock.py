"""Agent Airlock host-side file exchange. Python 3.12+, Windows, standard library only."""
import ctypes
import base64
import gzip
from dataclasses import dataclass, field
from datetime import datetime
import math
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import tkinter as tk
from pathlib import Path, PureWindowsPath
from tkinter import ttk, messagebox
import zipfile
from console_ui import ProxyPanel, apply_theme
from docs_ui import DocumentationPanel
from hardware_monitor import HardwareMonitor
from control_ui import ControlPanel
from airlock_config import (PROJECTS as CONFIG, STATE, BACKUPS,
                            initialize, load_projects, load_gateways, save_settings, save_gateways)

HERE = Path(__file__).resolve().parent
MAX_SINGLE = 2 * 1024**3
MAX_TOTAL = 20 * 1024**3
MAX_FILES = 100_000
META_ENTRY = "::qwen-exchange-metadata"
MAX_META = 32 * 1024**2

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def reparse(path):
    s = path.lstat()
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400)

def safe_root(path):
    path = Path(os.path.abspath(path))
    for p in reversed([path, *path.parents]):
        if p.exists() or p.is_symlink():
            if reparse(p):
                raise ValueError(f"Reparse point not supported: {p}")
    if not path.is_dir():
        raise ValueError(f"Project folder does not exist: {path}")
    return path

def ensure_separate_project(root, application=HERE):
    # Portable configuration and host backups must never become transfer
    # inputs or destinations, even if the user selects an ancestor folder.
    root, application = root.resolve(), application.resolve()
    if root.is_relative_to(application) or application.is_relative_to(root):
        raise ValueError("Select a project outside the Agent Airlock installation; config and data must not be synchronized.")


def parts(name):
    if not name or "\\" in name:
        raise ValueError(f"Unsafe archive path: {name!r}")
    result = name.split("/")
    for p in result:
        if (p in ("", ".", "..") or p[-1] in ". " or
            any(ord(c) < 32 or c in '<>:"|?*' for c in p) or
            PureWindowsPath(p).is_reserved()):
            raise ValueError(f"Unsafe Windows path: {name!r}")
    return result

def safe_dest(root, name):
    pp = parts(name)
    current = root
    for i, p in enumerate(pp):
        current = current / p
        if current.exists() or current.is_symlink():
            if reparse(current):
                raise ValueError(f"Reparse point not supported: {current}")
            if i < len(pp)-1 and not current.is_dir():
                raise ValueError(f"Not a directory: {current}")
            if i == len(pp)-1 and not current.is_file():
                raise ValueError(f"Not a regular file: {current}")
    return current

def glob_regex(pattern):
    """Subset of gitignore syntax: *, ?, **, root anchoring, directory suffix."""
    if not isinstance(pattern, str):
        raise ValueError("Exclusions must be strings")
    if pattern.startswith("#") or not pattern.strip():
        return None
    if pattern.startswith("!") or "[" in pattern or "\\" in pattern:
        raise ValueError(f"Unsupported exclusion syntax: {pattern!r}")
    directory = pattern.endswith("/")
    p = pattern.rstrip("/")
    anchored = p.startswith("/")
    p = p.lstrip("/")
    if not p:
        raise ValueError("Empty exclusion pattern")
    prefix = "^" if anchored or "/" in p else r"^(?:.*/)?"
    result = ""
    i = 0
    while i < len(p):
        if p[i:i+3] == "**/":
            result += "(?:.*/)?"
            i += 3
        elif p[i:i+2] == "**":
            result += ".*"
            i += 2
        elif p[i] == "*":
            result += "[^/]*"
            i += 1
        elif p[i] == "?":
            result += "[^/]"
            i += 1
        else:
            result += re.escape(p[i])
            i += 1
    return {"regex": "(?i)" + prefix + result + "$", "dir": directory}

def rules(patterns):
    return [x for x in (glob_regex(p) for p in [".git", *patterns]) if x]

def excluded(name, is_dir, rr):
    # Check ancestors too, for paths received from an untrusted guest.
    pp = name.split("/")
    for i in range(1, len(pp)+1):
        p = "/".join(pp[:i])
        d = i < len(pp) or is_dir
        if any((not r["dir"] or d) and re.search(r["regex"], p) for r in rr):
            return True
    return False

def scan(root, rr):
    def walk_error(error):
        raise error
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        base = Path(directory)
        dirs[:] = [d for d in dirs if not excluded((base/d).relative_to(root).as_posix(), True, rr)]
        for d in dirs:
            if reparse(base/d):
                raise ValueError(f"Reparse point found; exclude it explicitly: {base/d}")
        for f in files:
            p = base/f
            name = p.relative_to(root).as_posix()
            if excluded(name, False, rr):
                continue
            parts(name)
            if reparse(p) or not p.is_file():
                raise ValueError(f"Not a regular file; exclude it: {p}")
            yield name, p

def write_timestamp_metadata(z, times):
    data = json.dumps(times, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_META:
        raise ValueError("Archive timestamp metadata too large")
    z.writestr(META_ENTRY, data)

def pack(root, archive, rr):
    manifest = {}
    total = 0
    times = {}
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as z:
        for name, p in scan(root, rr):
            before = p.stat()
            if len(manifest) >= MAX_FILES or before.st_size > MAX_SINGLE:
                raise ValueError("Archive file count/size limit exceeded")
            zi = zipfile.ZipInfo.from_file(p, arcname=name, strict_timestamps=False)
            zi.compress_type = zipfile.ZIP_DEFLATED
            h = hashlib.sha256()
            with p.open("rb") as src, z.open(zi, "w", force_zip64=True) as dst:
                while (data := src.read(1024*1024)):
                    h.update(data)
                    total += len(data)
                    if total > MAX_TOTAL:
                        raise ValueError("Archive size limit exceeded")
                    dst.write(data)
            after = p.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError(f"File changed while packing: {name}")
            manifest[name] = h.hexdigest()
            times[name] = before.st_mtime_ns // 1_000_000
        write_timestamp_metadata(z, times)
    return manifest

def unpack(archive, staging, rr):
    manifest = {}
    seen = set()
    total = 0
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        if len(infos) > MAX_FILES + 1:
            raise ValueError("Too many archive entries")
        for info in infos:
            name = info.filename
            if name == META_ENTRY:
                continue
            pp = parts(name.rstrip("/") if info.is_dir() else name)
            if info.is_dir():
                continue
            if excluded(name, False, rr):
                continue
            key = name.casefold()
            if key in seen:
                raise ValueError(f"Duplicate archive entry: {name}")
            seen.add(key)
            mode = (info.external_attr >> 16) & 0o170000
            if mode not in (0, stat.S_IFREG) or info.flag_bits & 1:
                raise ValueError(f"Unsupported archive entry: {name}")
            if info.file_size > MAX_SINGLE or total + info.file_size > MAX_TOTAL:
                raise ValueError("Archive size limit exceeded")
            dest = safe_dest(staging, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            count = 0
            with z.open(info) as src, dest.open("xb") as dst:
                while (data := src.read(1024*1024)):
                    count += len(data)
                    total += len(data)
                    if count > info.file_size or total > MAX_TOTAL:
                        raise ValueError("Unexpected archive expansion")
                    h.update(data)
                    dst.write(data)
            if count != info.file_size:
                raise ValueError("Incomplete archive entry")
            manifest[name] = h.hexdigest()
    return manifest

def compare(root, incoming, base, rr):
    rows = []
    baseline = {k.casefold(): (k,v) for k,v in base.items()}
    incoming_keys = {k.casefold() for k in incoming}
    for name, remote in sorted(incoming.items(), key=lambda e: e[0].casefold()):
        dest = safe_dest(root, name)
        local = sha(dest) if dest.exists() else None
        old = baseline.get(name.casefold(), (None,None))[1]
        if local == remote or (old is not None and old == remote):
            continue
        if old is not None and local != old:
            status = "Conflict"
        elif old is None and local is not None and base:
            status = "Conflict"
        else:
            status = "Overwrite" if local is not None else "Create"
        rows.append((name, status, local, remote))
    for name, digest in base.items():
        if name.casefold() not in incoming_keys and not excluded(name, False, rr):
            p = safe_dest(root, name)
            if p.exists():
                rows.append((name, "Missing in VM (not applied)", sha(p), None))
    return rows

def apply_files(root, staging, selected, rr, backups):
    # Revalidate every selected path/hash before touching any project file.
    root = safe_root(root)
    staging = safe_root(staging)
    backups = safe_root(backups)
    for name, status, local, remote in selected:
        if remote is None or excluded(name, False, rr):
            raise ValueError(f"Not applicable: {name}")
        p = safe_dest(root, name)
        if (sha(p) if p.exists() else None) != local:
            raise ValueError(f"Host file changed since preview: {name}. Retrieve again.")
        if sha(safe_dest(staging, name)) != remote:
            raise ValueError(f"Staging file changed: {name}")
    # Back up before replacing; original content stays available on partial failure.
    for name, status, local, remote in selected:
        if local is not None:
            p = safe_dest(root, name)
            b = safe_dest(backups, name)
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, b)
    for name, status, local, remote in selected:
        p = safe_dest(root, name)
        if (sha(p) if p.exists() else None) != local:
            raise ValueError(f"Host file changed during apply: {name}")
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".airlock-", dir=p.parent)
        os.close(fd)
        try:
            shutil.copyfile(safe_dest(staging, name), tmp)
            if sha(Path(tmp)) != remote:
                raise ValueError("Staging content changed")
            if local is None:
                # On Windows rename fails rather than overwriting an existing file.
                os.rename(tmp, p)
            else:
                os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

def psquote(s):
    return "'" + str(s).replace("'", "''") + "'"

# This script is executed *in the guest*. Only regular included files are packed.
PACK_REMOTE = r"""
param($root,$zip,$rulesJson,$maxSingle,$maxTotal,$maxFiles)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$rules = @(ConvertFrom-Json $rulesJson)
$root = [IO.Path]::GetFullPath($root).TrimEnd('\')
if (!(Test-Path -LiteralPath $root)) {
    $empty=[IO.Compression.ZipFile]::Open($zip,[IO.Compression.ZipArchiveMode]::Create)
    $empty.Dispose(); return
}
if (!(Test-Path -LiteralPath $root -PathType Container)) {throw "Guest project is not a directory: $root"}
$rootItem = Get-Item -LiteralPath $root -Force
if ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw "Guest root is a reparse point"}
$zipFile = [IO.Compression.ZipFile]::Open($zip,[IO.Compression.ZipArchiveMode]::Create)
$counter = @{count=0; bytes=[long]0}
$times=@{}
function Walk($dir) {
    foreach ($f in Get-ChildItem -LiteralPath $dir -Force) {
        $rel = $f.FullName.Substring($root.Length+1).Replace('\','/')
        $skip = $false
        foreach ($rule in $rules) {
            if ((-not $rule.dir -or $f.PSIsContainer) -and $rel -match $rule.regex) {$skip=$true;break}
        }
        if ($skip) {continue}
        if ($f.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw "Guest reparse point: $rel"}
        if ($f.PSIsContainer) {Walk $f.FullName;continue}
        $counter.count++
        $counter.bytes += $f.Length
        if ($counter.count -gt $maxFiles -or $f.Length -gt $maxSingle -or $counter.bytes -gt $maxTotal) {throw "Guest archive limit exceeded"}
        [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zipFile,$f.FullName,$rel,[IO.Compression.CompressionLevel]::Fastest)
        $times[$rel]=([DateTimeOffset]::new($f.LastWriteTimeUtc)).ToUnixTimeMilliseconds()
    }
}
try {
    Walk $root
    $entry=$zipFile.CreateEntry('::qwen-exchange-metadata')
    $w=[IO.StreamWriter]::new($entry.Open(),[Text.UTF8Encoding]::new($false))
    try {$w.Write((ConvertTo-Json -InputObject $times -Compress))} finally {$w.Dispose()}
} finally {$zipFile.Dispose()}
"""
UNPACK_REMOTE = r"""
param($root,$zip,$temp)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$unpack = Join-Path $temp 'unpacked'
[void][IO.Directory]::CreateDirectory($unpack)
$z=[IO.Compression.ZipFile]::OpenRead($zip)
try {
    $meta=$z.GetEntry('::qwen-exchange-metadata')
    if (!$meta -or $meta.Length -gt 33554432) {throw 'Missing or invalid timestamp metadata'}
    $reader=[IO.StreamReader]::new($meta.Open())
    try {$times=ConvertFrom-Json ($reader.ReadToEnd())} finally {$reader.Dispose()}
    foreach ($entry in $z.Entries) {
        if ($entry.FullName -eq '::qwen-exchange-metadata') {continue}
        $path=[IO.Path]::GetFullPath([IO.Path]::Combine($unpack,$entry.FullName))
        if (!$path.StartsWith($unpack+'\',[StringComparison]::OrdinalIgnoreCase)) {throw 'Unsafe archive path'}
        $stamp=$times.PSObject.Properties[$entry.FullName]
        if ($null -eq $stamp -or $null -eq $stamp.Value) {throw 'Missing file timestamp'}
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,$path,$false)
        [IO.File]::SetLastWriteTimeUtc($path,[DateTimeOffset]::FromUnixTimeMilliseconds([long]$stamp.Value).UtcDateTime)
    }
} finally {$z.Dispose()}
[void](New-Item -ItemType Directory -Path $root -Force)
foreach ($f in Get-ChildItem -LiteralPath $unpack -Force -File -Recurse) {
    $relative = $f.FullName.Substring($unpack.Length+1)
    $dest = Join-Path $root $relative
    [void](New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force)
    Copy-Item -LiteralPath $f.FullName -Destination $dest -Force
    [IO.File]::SetLastWriteTimeUtc($dest,$f.LastWriteTimeUtc)
}
"""

# The worker accepts only fixed transfer and VM operations over a private local pipe.
# It never receives a host path or arbitrary PowerShell code from the GUI.
WORKER_PS = r"""
$ErrorActionPreference='Stop'
$session=$null
$pipe=$null
$privateDir=$null
$reader=$null
$writer=$null
$maxZip=[long]22548578304

function Reply($value) {
    $data=[Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $value -Compress -Depth 10))
    $writer.Write([int]$data.Length)
    $writer.Write([byte[]]$data)
    $writer.Flush()
}
function Read-Request {
    $n=$reader.ReadInt32()
    if ($n -lt 1 -or $n -gt 1048576) {throw 'Invalid request length'}
    $data=$reader.ReadBytes($n)
    if ($data.Length -ne $n) {throw 'Incomplete request'}
    ConvertFrom-Json ([Text.Encoding]::UTF8.GetString($data))
}
function Ensure-Session {
    if ($script:session) {
        try {
            if ($script:session.State -ne 'Opened') {throw 'Session closed'}
            [void](Invoke-Command -Session $script:session -ScriptBlock {1} -ErrorAction Stop)
            return
        } catch {
            Remove-PSSession $script:session -ErrorAction SilentlyContinue
            $script:session=$null
        }
    }
    $cred=Get-Credential -Message 'Enter the VM guest account credentials (not host credentials)'
    if (!$cred) {throw 'Credential prompt cancelled'}
    $script:session=New-PSSession -VMName $vm -Credential $cred -ErrorAction Stop
}
try {
    # Deny network logons; allow only the local initiating account.
    $sid=[Security.Principal.SecurityIdentifier]::new($clientSid)
    $network=[Security.Principal.SecurityIdentifier]::new('S-1-5-2')
    $security=[IO.Pipes.PipeSecurity]::new()
    $security.SetAccessRuleProtection($true,$false)
    $security.AddAccessRule([IO.Pipes.PipeAccessRule]::new($network,[IO.Pipes.PipeAccessRights]::FullControl,[Security.AccessControl.AccessControlType]::Deny))
    $security.AddAccessRule([IO.Pipes.PipeAccessRule]::new($sid,[IO.Pipes.PipeAccessRights]::FullControl,[Security.AccessControl.AccessControlType]::Allow))
    $pipe=[IO.Pipes.NamedPipeServerStream]::new($pipeName,[IO.Pipes.PipeDirection]::InOut,1,[IO.Pipes.PipeTransmissionMode]::Byte,[IO.Pipes.PipeOptions]::Asynchronous,65536,65536,$security)
    $wait=$pipe.BeginWaitForConnection($null,$null)
    if (!$wait.AsyncWaitHandle.WaitOne(120000)) {throw 'GUI did not connect'}
    $pipe.EndWaitForConnection($wait)
    $reader=[IO.BinaryReader]::new($pipe)
    $writer=[IO.BinaryWriter]::new($pipe)

    # Fixed private archive path, not a GUI/guest-supplied host destination.
    $admin=[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    $system=[Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $acl=[Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true,$false)
    foreach ($principal in @($admin,$system)) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($principal,[Security.AccessControl.FileSystemRights]::FullControl,
            [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',[Security.AccessControl.PropagationFlags]::None,[Security.AccessControl.AccessControlType]::Allow))
    }
    $privateDir=Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) ('AgentAirlock-'+[guid]::NewGuid())
    [void][IO.Directory]::CreateDirectory($privateDir,$acl)
    $local=Join-Path $privateDir 'exchange.zip'
    Reply @{ok=$true}
    while ($true) {
        try {$req=Read-Request} catch [IO.EndOfStreamException] {break}
        if ($req.op -eq 'close') {Reply @{ok=$true};break}
        if ($req.op -in @('vm_status','vm_start','vm_pause','vm_save')) {
            try {
                # Exact configured name, never a caller-controlled wildcard or script.
                $target=Get-VM -Name ([System.Management.Automation.WildcardPattern]::Escape($vm)) -ErrorAction Stop
                if (@($target).Count -ne 1 -or $target.Name -ne $vm) {throw 'Configured VM not found'}
                switch ($req.op) {
                    'vm_start' {
                        if ($target.State -eq 'Paused') {Resume-VM -VM $target -ErrorAction Stop}
                        elseif ($target.State -in @('Off','Saved')) {Start-VM -VM $target -ErrorAction Stop}
                        elseif ($target.State -ne 'Running') {throw 'VM cannot start from its current state'}
                    }
                    'vm_pause' {
                        if ($target.State -ne 'Running') {throw 'Only a running VM can be paused'}
                        Suspend-VM -VM $target -ErrorAction Stop
                    }
                    'vm_save' {
                        if ($target.State -notin @('Running','Paused')) {throw 'Only a running or paused VM can be saved'}
                        Save-VM -VM $target -ErrorAction Stop
                    }
                }
                $target=Get-VM -Id $target.Id -ErrorAction Stop
                Reply @{ok=$true;state=[string]$target.State;memory=[long]$target.MemoryAssigned}
            } catch {Reply @{ok=$false;error=$_.Exception.Message}}
            continue
        }
        if ($req.op -notin @('send','retrieve')) {throw 'Unsupported operation'}
        $send=$req.op -eq 'send'
        $guest=[string]$req.guest
        $rulesJson=[string]$req.rules
        if ($guest -notmatch '^[A-Za-z]:\\[^\\]' -or $guest.Length -gt 2048) {throw 'Invalid guest project path'}
        if (Test-Path -LiteralPath $local) {Remove-Item -LiteralPath $local -Force}
        if ($send) {
            # Consume upload before prompting / starting remote operations.
            $remaining=[long]$req.size
            if ($remaining -lt 1 -or $remaining -gt $maxZip) {throw 'Invalid archive length'}
            $fs=[IO.File]::Open($local,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write)
            try {
                while ($remaining -gt 0) {
                    $count=[int][Math]::Min([long]1048576,$remaining)
                    $data=$reader.ReadBytes($count)
                    if ($data.Length -ne $count) {throw 'Incomplete upload'}
                    $fs.Write($data,0,$data.Length)
                    $remaining-=$data.Length
                }
            } finally {$fs.Dispose()}
        }
        $remoteDir=$null
        $failure=$null
        try {
            Ensure-Session
            $remoteDir=Invoke-Command -Session $session -ScriptBlock {
                $d=Join-Path $env:TEMP ('AgentAirlock-'+[guid]::NewGuid())
                [void](New-Item -ItemType Directory -Path $d)
                $d
            } -ErrorAction Stop
            $remoteZip=[IO.Path]::Combine([string]$remoteDir,'exchange.zip')
            if ($send) {
                Copy-Item -LiteralPath $local -Destination $remoteZip -ToSession $session -ErrorAction Stop
                Invoke-Command -Session $session -ScriptBlock {__UNPACK__} -ArgumentList $guest,$remoteZip,$remoteDir -ErrorAction Stop
            } else {
                Invoke-Command -Session $session -ScriptBlock {__PACK__} -ArgumentList $guest,$remoteZip,$rulesJson,__LIMITS__ -ErrorAction Stop
                Copy-Item -LiteralPath $remoteZip -Destination $local -FromSession $session -ErrorAction Stop
                $size=(Get-Item -LiteralPath $local).Length
                if ($size -lt 1 -or $size -gt $maxZip) {throw 'Invalid returned archive length'}
            }
        } catch {
            $failure=$_.Exception.Message
        } finally {
            if ($remoteDir -and $session -and $session.State -eq 'Opened') {
                try {Invoke-Command -Session $session -ScriptBlock {param($d) Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue} -ArgumentList $remoteDir -ErrorAction Stop} catch {}
            }
        }
        if ($failure) {Reply @{ok=$false;error=$failure};continue}
        if ($send) {Reply @{ok=$true}} else {
            Reply @{ok=$true;size=$size}
            $fs=[IO.File]::OpenRead($local)
            try {$fs.CopyTo($pipe);$pipe.Flush()} finally {$fs.Dispose()}
        }
        Remove-Item -LiteralPath $local -Force
    }
} catch {
    Write-Host ('Agent Airlock worker stopped: '+$_.Exception.Message) -ForegroundColor Red
} finally {
    if ($session) {Remove-PSSession $session -ErrorAction SilentlyContinue}
    if ($pipe) {$pipe.Dispose()}
    if ($privateDir) {Remove-Item -LiteralPath $privateDir -Recurse -Force -ErrorAction SilentlyContinue}
}
"""

MAX_ZIP = 21 * 1024**3

def write_all(stream, data):
    view = memoryview(data)
    while view:
        count = stream.write(view)
        if not count:
            raise OSError("Transfer pipe closed")
        view = view[count:]

def read_exact(stream, size):
    result = bytearray()
    while len(result) < size:
        data = stream.read(size - len(result))
        if not data:
            raise EOFError("Transfer pipe closed")
        result.extend(data)
    return bytes(result)

def write_frame(stream, data):
    import struct
    raw = json.dumps(data, ensure_ascii=True).encode("utf-8")
    if len(raw) > 1024**2:
        raise ValueError("Transfer request is too large")
    write_all(stream, struct.pack("<I", len(raw)))
    write_all(stream, raw)

def read_frame(stream):
    import struct
    size, = struct.unpack("<I", read_exact(stream, 4))
    if not 0 < size <= 1024**2:
        raise ValueError("Invalid response size")
    return json.loads(read_exact(stream, size))

class TransferError(RuntimeError):
    """A transfer failed but the worker's request channel remains usable."""

def encode_worker(script):
    # Compress the fixed, locally constructed script before encoding it for
    # PowerShell. Nested Start-Process commands must fit the Windows command line.
    payload = base64.b64encode(gzip.compress(script.encode("utf-8"))).decode("ascii")
    bootstrap = (
        "$m=[IO.MemoryStream]::new([Convert]::FromBase64String('" + payload + "'));"
        "$g=[IO.Compression.GZipStream]::new($m,[IO.Compression.CompressionMode]::Decompress);"
        "$r=[IO.StreamReader]::new($g,[Text.Encoding]::UTF8);"
        "$s=$r.ReadToEnd();$r.Dispose();$m.Dispose();"
        ". ([ScriptBlock]::Create($s))"
    )
    return base64.b64encode(bootstrap.encode("utf-16le")).decode("ascii")


class PersistentTransfer:
    def __init__(self, show_console=False):
        self.show_console = show_console
        self.pipe = None
        self.launcher = None
        self.vm = None

    def start_worker(self, vm):
        import time
        import uuid
        if self.pipe is not None and self.vm == vm:
            return
        self.close()
        name = "AgentAirlock-" + uuid.uuid4().hex
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        identity = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"],
                                           creationflags=flags, text=True)
        match = re.search(r"S-1-[0-9-]+", identity)
        if not match:
            raise RuntimeError("Cannot determine host user's Windows SID")
        script = ("$vm=" + psquote(vm) + "\n$pipeName=" + psquote(name)
                  + "\n$clientSid=" + psquote(match.group(0)) + "\n"
                  + WORKER_PS.replace("__UNPACK__", UNPACK_REMOTE)
                    .replace("__PACK__", PACK_REMOTE)
                    .replace("__LIMITS__", f"{MAX_SINGLE},{MAX_TOTAL},{MAX_FILES}"))
        encoded = encode_worker(script)
        if len(encoded) > 29000:
            raise ValueError("Worker command too long")
        window_style = "Normal" if self.show_console else "Hidden"
        launch = (
            "$ErrorActionPreference='Stop'; "
            "$p=Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') "
            f"-Verb RunAs -WindowStyle {window_style} -ArgumentList '-NoProfile -EncodedCommand {encoded}' -Wait -PassThru; exit $p.ExitCode"
        )
        self.launcher = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", launch],
            creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        path = r"\\.\pipe" + chr(92) + name
        deadline = time.monotonic() + 120
        try:
            while time.monotonic() < deadline:
                if self.launcher.poll() is not None:
                    raise RuntimeError("PowerShell worker could not start (UAC cancelled or startup failed)")
                try:
                    self.pipe = open(path, "r+b", buffering=0)
                    break
                except OSError:
                    time.sleep(0.2)
            else:
                raise TimeoutError("PowerShell worker did not connect")
            ready = read_frame(self.pipe)
            if not ready.get("ok"):
                raise RuntimeError("PowerShell worker initialization failed")
            self.vm = vm
        except Exception:
            self.abort()
            raise

    def vm_control(self, vm, op):
        if op not in ("vm_status", "vm_start", "vm_pause", "vm_save"):
            raise ValueError("Unsupported VM operation")
        self.start_worker(vm)
        try:
            write_frame(self.pipe, {"op": op})
            reply = read_frame(self.pipe)
            if not reply.get("ok"):
                raise TransferError(reply.get("error", "VM operation failed"))
            if not isinstance(reply.get("state"), str) or type(reply.get("memory")) is not int or reply["memory"] < 0:
                raise ValueError("Invalid VM status response")
            return reply["state"], reply["memory"]
        except TransferError:
            raise
        except Exception:
            self.abort()
            raise

    def transfer(self, vm, guest, archive, rr, send):
        self.start_worker(vm)
        request = {"op": "send" if send else "retrieve", "guest": guest,
                   "rules": json.dumps(rr, ensure_ascii=True)}
        if send:
            request["size"] = archive.stat().st_size
            if not 0 < request["size"] <= MAX_ZIP:
                raise ValueError("Invalid archive length")
        try:
            write_frame(self.pipe, request)
            if send:
                with archive.open("rb") as f:
                    remaining = request["size"]
                    while remaining:
                        data = f.read(min(1024**2, remaining))
                        if not data:
                            raise OSError("Archive changed during transfer")
                        write_all(self.pipe, data)
                        remaining -= len(data)
            reply = read_frame(self.pipe)
            if not reply.get("ok"):
                raise TransferError(reply.get("error", "Transfer failed"))
            if not send:
                size = reply["size"]
                if not isinstance(size, int) or not 0 < size <= MAX_ZIP:
                    raise ValueError("Invalid returned archive length")
                with archive.open("xb") as f:
                    remaining = size
                    while remaining:
                        data = read_exact(self.pipe, min(1024**2, remaining))
                        f.write(data)
                        remaining -= len(data)
        except TransferError:
            raise
        except Exception:
            self.abort()
            raise

    def abort(self):
        if self.pipe is not None:
            self.pipe.close()
        self.pipe = None
        self.vm = None
        # The worker exits on pipe EOF. The launcher waits for it.
        self.launcher = None

    def close(self):
        if self.pipe is not None:
            try:
                write_frame(self.pipe, {"op": "close"})
                read_frame(self.pipe)
            except (OSError, EOFError, ValueError):
                pass
        self.abort()


def state_path(profile, config):
    key = hashlib.sha256(json.dumps([profile,config["host"],config["guest"]]).encode()).hexdigest()[:16]
    return STATE / (key + ".json")

@dataclass(frozen=True)
class FileMeta:
    name: str
    digest: str
    size: int
    mtime: float

@dataclass
class SyncRow:
    name: str
    left: FileMeta | None
    right: FileMeta | None
    action: str
    reason: str
    calculated_action: str = field(init=False)
    calculated_reason: str = field(init=False)

    def __post_init__(self):
        self.calculated_action=self.action
        self.calculated_reason=self.reason

def inventory(root, rr):
    result = {}
    for name,p in scan(root,rr):
        before=p.stat()
        digest=sha(p)
        after=p.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
            raise ValueError(f"File changed while comparing: {name}")
        key=name.casefold()
        if key in result:
            raise ValueError(f"Case-insensitive path collision: {name}")
        result[key]=FileMeta(name,digest,after.st_size,after.st_mtime)
    return result

def archive_inventory(archive, staging, rr):
    manifest=unpack(archive,staging,rr)
    with zipfile.ZipFile(archive) as z:
        meta_entries=[i for i in z.infolist() if i.filename==META_ENTRY]
        dates={}
        if meta_entries:
            if len(meta_entries)!=1 or meta_entries[0].file_size>MAX_META:
                raise ValueError("Invalid archive metadata")
            dates=json.loads(z.read(meta_entries[0]).decode("utf-8-sig"))
            if not isinstance(dates,dict):
                raise ValueError("Invalid timestamp metadata")
        result={}
        for name,digest in manifest.items():
            info=z.getinfo(name)
            raw=dates.get(name)
            if isinstance(raw,(int,float)) and math.isfinite(raw):
                mtime=raw/1000
                if not 0<=mtime<=4102444800:
                    mtime=0
            else:
                # Compatibility fallback for older worker archives.
                try:mtime=datetime(*info.date_time).timestamp()
                except (ValueError,OSError,OverflowError):mtime=0
            result[name.casefold()]=FileMeta(name,digest,info.file_size,mtime)
    return result

def make_rows(left,right,baseline):
    old={name.casefold():digest for name,digest in baseline.items()}
    rows={}
    for key in sorted(left.keys()|right.keys()):
        l,r=left.get(key),right.get(key)
        name=(l or r).name
        if l is None:
            action,reason="←","VM only"
        elif r is None:
            action,reason="→","Host only"
        elif l.digest==r.digest:
            action,reason="=","Same content" if abs(l.mtime-r.mtime)<=2 else "Same content, different dates"
        elif key in old:
            if l.digest==old[key]:
                action,reason="←","VM changed"
            elif r.digest==old[key]:
                action,reason="→","Host changed"
            else:
                action,reason="≠","Both changed / conflict"
        elif l.mtime>0 and r.mtime>0 and l.mtime-r.mtime>2:
            action,reason="→","Host newer (no baseline)"
        elif l.mtime>0 and r.mtime>0 and r.mtime-l.mtime>2:
            action,reason="←","VM newer (no baseline)"
        else:
            action,reason="≠","Different / no reliable direction"
        rows[key]=SyncRow(name,l,r,action,reason)
    return rows

def visible_actions(rows, enabled):
    return [row for row in rows.values() if row.action in enabled and row.action in ("←","→")]

def mark_rows(rows,keys,direction):
    if direction not in ("←","→","≠","restore"):
        raise ValueError("Invalid copy direction")
    changed=0
    for key in keys:
        row=rows[key]
        if direction=="restore":
            row.action=row.calculated_action
            row.reason=row.calculated_reason
            changed+=1
            continue
        if direction=="≠" and row.left and row.right and row.left.digest==row.right.digest:
            row.action="="
            row.reason="Same content" if abs(row.left.mtime-row.right.mtime)<=2 else "Same content, different dates"
            changed+=1
            continue
        if (direction=="←" and row.right is None) or (direction=="→" and row.left is None):
            continue
        row.action=direction
        row.reason="Unmarked" if direction=="≠" else "Manual direction"
        changed+=1
    return changed

def digest_or_none(info):
    return info.digest if info else None

def verify_snapshot(rows,left,right):
    for row in rows:
        key=row.name.casefold()
        if digest_or_none(row.left)!=digest_or_none(left.get(key)) or digest_or_none(row.right)!=digest_or_none(right.get(key)):
            raise ValueError(f"Changed since comparison: {row.name}. Compare again.")

def verify_transfers(planned, left, right):
    """Both post-sync copies must match the selected source's pre-copy hash."""
    failures=[]
    for row in planned:
        key=row.name.casefold()
        expected=(row.left if row.action=="→" else row.right).digest
        if digest_or_none(left.get(key))!=expected or digest_or_none(right.get(key))!=expected:
            failures.append(key)
    return failures

def post_sync_rows(planned,left,right,baseline):
    failures=verify_transfers(planned,left,right)
    originals={r.name.casefold():r for r in planned}
    rows=make_rows(left,right,baseline)
    for key in failures:
        if key not in rows:
            old=originals[key]
            rows[key]=SyncRow(old.name,None,None,"≠","Verification failed: missing on both sides")
        else:
            row=rows[key]
            row.action=row.calculated_action="≠"
            row.reason=row.calculated_reason="Verification failed"
    remember(baseline,rows.values(),only_equal=True)
    return dict(sorted(rows.items())),failures

def remember(baseline,rows,only_equal=False):
    for row in rows:
        if row.action=="=":
            baseline[row.name.casefold()]=row.left.digest
        elif not only_equal and row.action in ("→","←"):
            baseline[row.name.casefold()]=(row.left if row.action=="→" else row.right).digest

def save_state(path,baseline):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".state-",dir=path.parent)
    os.close(fd)
    try:
        Path(tmp).write_text(json.dumps(baseline),encoding="utf-8")
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def pack_selected(root,archive,rows,rr):
    total=0
    times={}
    with zipfile.ZipFile(archive,"w",zipfile.ZIP_DEFLATED,compresslevel=3) as z:
        for row in rows:
            info=row.left
            name=row.right.name if row.right else info.name
            if excluded(name,False,rr):
                raise ValueError(f"Excluded file: {name}")
            p=safe_dest(root,info.name)
            before=p.stat()
            if before.st_size>MAX_SINGLE:
                raise ValueError("Archive file size limit exceeded")
            zi=zipfile.ZipInfo.from_file(p,arcname=name,strict_timestamps=False)
            zi.compress_type=zipfile.ZIP_DEFLATED
            h=hashlib.sha256()
            with p.open("rb") as src,z.open(zi,"w",force_zip64=True) as dst:
                while data:=src.read(1024*1024):
                    total+=len(data)
                    if total>MAX_TOTAL:raise ValueError("Archive size limit exceeded")
                    h.update(data);dst.write(data)
            after=p.stat()
            if h.hexdigest()!=info.digest or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                raise ValueError(f"Host changed since comparison: {name}")
            times[name]=before.st_mtime_ns//1_000_000
        write_timestamp_metadata(z,times)

def fmt_size(meta):
    return f"{meta.size:,}" if meta else ""

def fmt_date(meta):
    if not meta or not meta.mtime:return ""
    try:return datetime.fromtimestamp(meta.mtime).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError,OSError,OverflowError):return "Unknown"


class App:
    def __init__(self, win):
        self.win=win
        self.config,self.settings,self.gateways=initialize()
        for profile in self.config["projects"].values():rules(profile["exclude"])
        self.project=tk.StringVar(value=next(iter(self.config["projects"])))
        self.info=tk.StringVar(value="Compare to scan the two project folders.")
        self.rows={}
        self.review=None
        self.busy=False
        self.worker=PersistentTransfer(self.settings["show_worker_console"])
        self.filters={d:tk.BooleanVar(value=d!="=") for d in ("→","←","=","≠")}
        self.win.protocol("WM_DELETE_WINDOW",self.on_close)
        win.title("Agent Airlock 0.8")
        win.geometry("1320x740")
        win.minsize(800,520)
        self.palette=apply_theme(win,self.settings["theme"])
        self.diff_windows=[]
        self.proxy_status=tk.StringVar(value="Proxy: Stopped")
        chrome=ttk.Frame(win,padding=(12,8));chrome.pack(fill="x")
        ttk.Label(chrome,text="Agent Airlock",font=("Segoe UI",13,"bold")).pack(side="left")
        self.theme_button=ttk.Button(chrome,command=self.toggle_theme)
        self.theme_button.pack(side="right",padx=(10,0))
        self.theme_button.configure(text="Light mode" if self.settings["theme"]=="dark" else "Dark mode")
        ttk.Label(chrome,textvariable=self.proxy_status,style="Status.TLabel").pack(side="right",padx=(8,0))
        ttk.Button(chrome,text="Config folder",command=lambda:os.startfile(str(CONFIG.parent))).pack(side="right")
        hardware=ttk.Frame(win,padding=(12,0,12,8));hardware.pack(fill="x")
        self.hardware=HardwareMonitor(win,hardware)
        tabs=ttk.Notebook(win);tabs.pack(fill="both",expand=True,padx=8,pady=(0,8))
        sync=ttk.Frame(tabs);tabs.add(sync,text="File synchronization")
        control=ttk.Frame(tabs);tabs.add(control,text="Control")
        proxy=ttk.Frame(tabs);tabs.add(proxy,text="Proxy monitor")
        docs=ttk.Frame(tabs);tabs.add(docs,text="Documentation")
        top=ttk.Frame(sync,padding=10);top.pack(fill="x")
        ttk.Label(top,text="Project:").pack(side="left")
        self.combo=ttk.Combobox(top,textvariable=self.project,values=list(self.config["projects"]),state="readonly",width=20)
        self.combo.pack(side="left",padx=8)
        self.combo.bind("<<ComboboxSelected>>",lambda e:self.clear())
        self.buttons=[]
        for label,fn in [("Compare",self.compare),("Synchronize",self.synchronize),
                         ("Edit projects",lambda:os.startfile(str(CONFIG))),("Reload projects",self.reload)]:
            b=ttk.Button(top,text=label,command=fn);b.pack(side="left",padx=4);self.buttons.append(b)
        paths=ttk.Frame(sync,padding=(10,0));paths.pack(fill="x")
        self.host_label=ttk.Label(paths);self.host_label.pack(side="left")
        self.guest_label=ttk.Label(paths);self.guest_label.pack(side="right")
        filters=ttk.Frame(sync,padding=(10,10));filters.pack(fill="x")
        ttk.Label(filters,text="Show / synchronize:").pack(side="left",padx=(0,8))
        for d,label in [("→","→ Host to VM"),("←","← VM to host"),("=","= Identical"),("≠","≠ Unassigned / conflict")]:
            b=ttk.Checkbutton(filters,text=label,variable=self.filters[d],command=self.refresh)
            b.pack(side="left",padx=5);self.buttons.append(b)
        self.count=ttk.Label(filters);self.count.pack(side="right")
        frame=ttk.Frame(sync,padding=(10,0));frame.pack(fill="both",expand=True)
        cols=("name","leftsize","leftdate","direction","rightdate","rightsize","reason")
        self.tree=ttk.Treeview(frame,columns=cols,show="headings",selectmode="extended")
        for c,title,width,anchor,stretch in [
            ("name","Relative path",310,"w",True),("leftsize","Host bytes",95,"e",False),
            ("leftdate","Host modified",150,"e",False),("direction","Copy",55,"center",False),
            ("rightdate","VM modified",150,"e",False),("rightsize","VM bytes",95,"e",False),
            ("reason","Comparison",205,"w",True)]:
            self.tree.heading(c,text=title,anchor=anchor)
            self.tree.column(c,width=width,anchor=anchor,stretch=stretch,minwidth=width)
        scroll=ttk.Scrollbar(frame,orient="vertical",command=self.tree.yview)
        hscroll=ttk.Scrollbar(frame,orient="horizontal",command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll.set,xscrollcommand=hscroll.set)
        self.tree.grid(row=0,column=0,sticky="nsew");scroll.grid(row=0,column=1,sticky="ns")
        hscroll.grid(row=1,column=0,sticky="ew")
        frame.rowconfigure(0,weight=1);frame.columnconfigure(0,weight=1)
        self.tree.bind("<Double-1>",self.diff)
        self.tree.bind("<Button-3>",self.context)
        self.menu=tk.Menu(win,tearoff=False)
        self.menu.add_command(label="Restore calculated direction",command=lambda:self.set_direction("restore"))
        self.menu.add_separator()
        self.menu.add_command(label="Unmark for copy",command=lambda:self.set_direction("≠"))
        self.menu.add_command(label="Copy VM to host  ←",command=lambda:self.set_direction("←"))
        self.menu.add_command(label="Copy host to VM  →",command=lambda:self.set_direction("→"))
        self.menu.add_separator()
        self.menu.add_command(label="Compare file contents",command=lambda:self.diff(None))
        ttk.Label(sync,textvariable=self.info,padding=(10,9),wraplength=1230).pack(anchor="w")
        self.apply_palette()
        self.clear()
        self.proxy=ProxyPanel(win,proxy,self.proxy_status,self.settings,self.persist_settings,self.gateways["network"])
        self.docs=DocumentationPanel(win,docs,self.settings,self.persist_settings,self.gateways,self.persist_documentation)
        self.control=ControlPanel(win,control,self.worker,lambda:self.config["vm"],self.controls,
                                  lambda:self.busy,self.gateways["network"]["ollama_port"])
        tabs.bind("<<NotebookTabChanged>>",lambda e:self.control.on_tab()
                  if tabs.select()==str(control) else None)
    def persist_settings(self):
        try:save_settings(self.settings)
        except OSError as e:messagebox.showerror("Preferences",str(e))
    def persist_documentation(self,cfg):
        # Avoid silently undoing manual gateway edits made during this session.
        if load_gateways()!=self.gateways:
            raise ValueError("gateways.json changed outside Agent Airlock. Restart the console before applying documentation settings.")
        updated={**self.gateways,"documentation":cfg}
        save_gateways(updated)
        self.gateways=updated
    def toggle_theme(self):
        self.settings["theme"]="light" if self.settings["theme"]=="dark" else "dark"
        self.palette=apply_theme(self.win,self.settings["theme"])
        self.theme_button.configure(text="Light mode" if self.settings["theme"]=="dark" else "Dark mode")
        self.apply_palette()
        self.persist_settings()
    def apply_palette(self):
        p=self.palette
        for tag,color in [("→",p["green"]),("←",p["blue"]),("≠",p["orange"]),("=",p["muted"])]:
            self.tree.tag_configure(tag,foreground=color)
        self.menu.configure(bg=p["panel"],fg=p["fg"],activebackground=p["selection"],activeforeground=p["fg"])
        for dialog,t in self.diff_windows[:]:
            if dialog.winfo_exists():
                dialog.configure(bg=p["bg"])
                t.configure(bg=p["field"],fg=p["fg"],insertbackground=p["fg"],selectbackground=p["selection"])
            else:self.diff_windows.remove((dialog,t))
    def on_close(self):
        if self.busy:
            messagebox.showinfo("Transfer running","Wait for the current operation to finish before closing.")
            return
        self.control.close()
        self.hardware.close()
        self.docs.close()
        self.proxy.close()
        self.worker.close()
        if self.review:self.review[0].cleanup()
        self.win.destroy()
    def clear(self):
        if self.review:self.review[0].cleanup()
        self.review=None;self.rows.clear()
        if self.tree.get_children():self.tree.delete(*self.tree.get_children())
        p=self.config["projects"][self.project.get()]
        self.host_label.configure(text="Host: "+p["host"])
        self.guest_label.configure(text=self.config["vm"]+": "+p["guest"])
        self.count.configure(text="0 files")
        self.info.set("Compare to scan both folders.")
    def reload(self):
        try:
            c=load_projects()
            for p in c["projects"].values():rules(p["exclude"])
            if not c["projects"]:raise ValueError("No project profiles")
            self.clear();self.config=c
            self.combo.configure(values=list(c["projects"]))
            if self.project.get() not in c["projects"]:self.project.set(next(iter(c["projects"])))
            self.clear()
            self.control.reset_vm()
        except Exception as e:messagebox.showerror("Config error",str(e))
    def controls(self,busy):
        self.busy=busy
        for b in self.buttons:b.configure(state="disabled" if busy else "normal")
        self.combo.configure(state="disabled" if busy else "readonly")
        if hasattr(self,"control"):self.control.update_buttons()
    def enabled(self):
        return {key for key,v in self.filters.items() if v.get()}
    def refresh(self):
        selected=set(self.tree.selection())
        children=self.tree.get_children()
        if children:self.tree.delete(*children)
        enabled=self.enabled()
        for key,row in self.rows.items():
            if row.action not in enabled:continue
            self.tree.insert("", "end",iid=key,values=(row.name,fmt_size(row.left),fmt_date(row.left),
                row.action,fmt_date(row.right),fmt_size(row.right),row.reason),tags=(row.action,))
        keep=selected.intersection(self.tree.get_children())
        if keep:self.tree.selection_set(tuple(keep))
        send=sum(r.action=="→" for r in visible_actions(self.rows,enabled))
        recv=sum(r.action=="←" for r in visible_actions(self.rows,enabled))
        self.count.configure(text=f"{len(self.tree.get_children()):,} / {len(self.rows):,} files · {send:,} → / {recv:,} ←")
    def context(self,event):
        if self.busy:return
        iid=self.tree.identify_row(event.y)
        if not iid:return
        if iid not in self.tree.selection():self.tree.selection_set(iid)
        self.tree.focus(iid)
        try:self.menu.tk_popup(event.x_root,event.y_root)
        finally:self.menu.grab_release()
    def set_direction(self,direction):
        if self.busy:return
        keys=list(self.tree.selection())
        changed=mark_rows(self.rows,keys,direction)
        self.refresh()
        self.info.set(f"Updated {changed} of {len(keys)} selected files. Only visible arrows will be synchronized.")
    def compare(self, verification=None):
        if self.busy:return
        try:
            profile=self.project.get()
            p=self.config["projects"][profile]
            root=safe_root(p["host"]);ensure_separate_project(root);rr=rules(p["exclude"])
            vm=self.config["vm"];guest=p["guest"]
            state=state_path(profile,p)
            self.clear();self.controls(True)
            self.info.set("Verifying transferred files and refreshing comparison..." if verification else
                          "Comparing content. First use may request UAC and guest credentials.")
        except Exception as e:messagebox.showerror("Error",str(e));return
        def worker():
            temp=tempfile.TemporaryDirectory(prefix="airlock-exchange-")
            try:
                folder=Path(temp.name);archive=folder/"exchange.zip"
                left=inventory(root,rr)
                self.worker.transfer(vm,guest,archive,rr,False)
                staging=folder/"files";staging.mkdir()
                right=archive_inventory(archive,staging,rr)
                base={k.casefold():v for k,v in json.loads(state.read_text()).items()} if state.exists() else {}
                if verification:
                    planned,_,_,_=verification
                    rows,failures=post_sync_rows(planned,left,right,base)
                else:
                    rows=make_rows(left,right,base)
                    remember(base,rows.values(),only_equal=True)
                    failures=[]
                save_state(state,base)
                archive.unlink()
                self.win.after(0,lambda:self.done_compare(temp,staging,root,rr,vm,guest,state,base,rows,verification,failures))
            except Exception as e:
                err=("Copies completed, but verification could not finish: " if verification else "")+str(e)
                temp.cleanup();self.win.after(0,lambda:self.fail(err))
        threading.Thread(target=worker,daemon=True).start()
    def done_compare(self,temp,staging,root,rr,vm,guest,state,base,rows,verification=None,failures=()):
        self.controls(False)
        self.review=(temp,staging,root,rr,vm,guest,state,base)
        self.rows=rows
        self.refresh()
        if verification:
            _,send,recv,backup=verification
            summary=f"Copied {send} → / {recv} ←. Verified {send+recv-len(failures)} of {send+recv} files."
            if failures:
                summary+=f" {len(failures)} verification failures; review the conflict rows."
                self.filters["≠"].set(True)
                self.refresh()
                messagebox.showwarning("Verification failed",summary+"\n\n"+ "\n".join(failures[:10]))
            if backup:summary+=f" Host backups: {backup}"
            self.info.set(summary)
        else:
            self.info.set("Compare complete. Right-click selection to mark directions; double-click to inspect a diff. Synchronize applies visible arrows only.")
    def fail(self,msg):
        self.controls(False);self.info.set("Operation stopped. Compare again before synchronizing.")
        self.clear()
        self.info.set("Operation stopped. Compare again before synchronizing.")
        messagebox.showerror("Exchange failed",msg)
    def diff(self,event):
        if self.busy or not self.review:return
        iid=self.tree.identify_row(event.y) if event else self.tree.focus()
        if not iid or iid not in self.rows:return
        row=self.rows[iid]
        _,staging,root,*_=self.review
        try:
            a=safe_dest(root,row.left.name) if row.left else None
            b=safe_dest(staging,row.right.name) if row.right else None
            if (a and a.stat().st_size>1024*1024) or (b and b.stat().st_size>1024*1024):raise ValueError("Large/binary file")
            old=a.read_bytes() if a else b""
            new=b.read_bytes() if b else b""
            if b"\0" in old or b"\0" in new:raise ValueError("Binary file")
            text="".join(difflib.unified_diff(old.decode("utf-8").splitlines(True),new.decode("utf-8").splitlines(True),fromfile="Host/"+row.name,tofile="VM/"+row.name))
            if not text:text="No text differences."
        except (UnicodeError,ValueError):
            text=f"{row.name}\nBinary or large file.\nHost SHA-256: {digest_or_none(row.left)}\nVM SHA-256: {digest_or_none(row.right)}"
        except Exception as e:text=str(e)
        dialog=tk.Toplevel(self.win);dialog.title(row.name);dialog.geometry("900x600")
        t=tk.Text(dialog,wrap="none",font=("Consolas",10));t.pack(fill="both",expand=True)
        t.insert("1.0",text);t.configure(state="disabled")
        self.diff_windows.append((dialog,t))
        self.apply_palette()
        def close_diff():
            self.diff_windows.remove((dialog,t))
            dialog.destroy()
        dialog.protocol("WM_DELETE_WINDOW",close_diff)
    def synchronize(self):
        if self.busy or not self.review:return
        actions=visible_actions(self.rows,self.enabled())
        if not actions:
            messagebox.showinfo("Synchronize","No visible files marked for copy.")
            return
        send=[r for r in actions if r.action=="→"]
        recv=[r for r in actions if r.action=="←"]
        msg=(f"Host → VM: {len(send):,} files, {sum(r.left.size for r in send):,} bytes\n"
             f"VM → Host: {len(recv):,} files, {sum(r.right.size for r in recv):,} bytes\n\n"
             "Only visible arrows will be applied. Hidden and unmarked files are untouched. "
             "Host overwrites are backed up. Stop the agent before continuing. Proceed?")
        if not messagebox.askyesno("Confirm synchronization",msg):return
        _,_,root,rr,vm,guest,state,base=self.review
        self.controls(True);self.info.set("Rechecking both sides before transferring selected files...")
        def worker():
            try:
                ensure_separate_project(safe_root(root))
                with tempfile.TemporaryDirectory(prefix="airlock-sync-") as directory:
                    folder=Path(directory);archive=folder/"fresh.zip"
                    left=inventory(root,rr)
                    self.worker.transfer(vm,guest,archive,rr,False)
                    fresh=folder/"files";fresh.mkdir()
                    right=archive_inventory(archive,fresh,rr)
                    verify_snapshot(actions,left,right)
                    archive.unlink()
                    if send:
                        outgoing=folder/"send.zip"
                        pack_selected(root,outgoing,send,rr)
                        self.worker.transfer(vm,guest,outgoing,rr,True)
                    backup=None
                    if recv:
                        BACKUPS.mkdir(parents=True,exist_ok=True)
                        backup=Path(tempfile.mkdtemp(prefix="apply-",dir=BACKUPS))
                        selected=[(r.left.name if r.left else r.right.name,
                                   "Overwrite" if r.left else "Create",
                                   digest_or_none(r.left),r.right.digest) for r in recv]
                        apply_files(root,fresh,selected,rr,backup)
                        # Match VM times on the imported host files where available.
                        for row,sel in zip(recv,selected):
                            if row.right.mtime:
                                p=safe_dest(root,sel[0])
                                os.utime(p,(p.stat().st_atime,row.right.mtime))
                self.win.after(0,lambda:self.done_sync(actions,len(send),len(recv),backup))
            except Exception as e:
                err=str(e)
                self.win.after(0,lambda:self.fail("Synchronization may be partial. "+err))
        threading.Thread(target=worker,daemon=True).start()
    def done_sync(self,actions,send,recv,backup):
        self.controls(False)
        self.compare(verification=(actions,send,recv,backup))


if __name__=="__main__":
    if os.name!="nt":
        raise SystemExit("Run this application on the Windows Hyper-V host.")
    if ctypes.windll.shell32.IsUserAnAdmin():
        raise SystemExit("Run the GUI as a normal user; only the transfer helper elevates.")
    window=tk.Tk()
    try:App(window)
    except Exception as e:
        messagebox.showerror("Agent Airlock",str(e));window.destroy();raise SystemExit(1)
    window.mainloop()
