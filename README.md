# Agent Airlock — version 0.8

A host-side console for isolated AI coding agents: review and synchronize
project files with a Windows Hyper-V VM, route local inference through a
restricted gateway, and selectively permit online technical documentation.

Requirements: Windows Hyper-V host and Windows guest (PowerShell Direct),
Python 3.12+ with Tkinter on the host. No third-party Python packages,
guest Python, shared host drive or guest Internet connection is required.
For inference, run Ollama on the host and a compatible agent on the guest
(e.g. OpenCode v2.6.7). The guest needs its own build/test tools.

## Setup assumptions

HOST means the Windows machine running Agent Airlock, not the VM.
The following names and addresses are examples, not required PC names:

- VM name: `AgentDev` (set `"vm"` in the project configuration)
- Internal switch: `AirlockNet`
- VM adapter: `Development`
- HOST IP: `10.77.77.1/24`; VM IP: `10.77.77.2/24`
- Ollama: `127.0.0.1:11434` on HOST
- VM-accessible gateway ports: `11435` (inference), `11436` (Learn),
  `11437` (web documentation).

Use an isolated internal Hyper-V switch, not an external switch or NAT.
Leave the guest's default gateway and DNS empty on the Development
adapter. Apply default-deny inbound/outbound Hyper-V extended ACLs to
that adapter, with only stateful outbound TCP allows to the three listed
HOST ports (higher weight than the deny rules). Scope the HOST Windows
Firewall inbound exceptions to these ports, HOST and VM addresses and
the internal vEthernet interface. Do not enable forwarding or NAT.
If using a separate maintenance adapter for installs, disconnect it at
the hypervisor before starting the agent. Verify both the allow and deny
cases from the guest. The app does not configure the VM or network for you.

The addresses, port numbers and inference model are configured in
`config/gateways.json`. The default model is `qwen3.6:35b`.
For a different compatible local Ollama model or isolated subnet, edit
that file, adjust the matching firewall/ACL rules and the guest agent's
provider/MCP URLs, then restart the console. The configured host and guest
addresses must be distinct RFC1918 IPv4 addresses; ports must be distinct
integers in the range 1024-65535. The Ollama upstream address is permanently
fixed to `127.0.0.1`; only its port and the allowed model can be changed.
The gateways bind only to the exact configured host address and accept
only the exact configured guest address. A private IP alone does not
guarantee isolation: use the internal virtual switch, not a LAN address.
Choose a model already installed locally in Ollama, disable Ollama cloud
features (`OLLAMA_NO_CLOUD=1`), and keep its API bound to loopback.

## Configuration and local data

All paths below are relative to the application folder (not the current
working directory).

| File or directory | Purpose |
| --- | --- |
| `config/projects.json` | Hyper-V VM name, project paths, exclusions |
| `config/settings.json` | Theme, inference/documentation autostart, worker console |
| `config/gateways.json` | Model, private host/guest IPs, ports, whitelist and request limits |
| `data/state/` | Existing synchronization hash baselines |
| `data/backups/` | Copies of overwritten host files |
| `data/migration-v1.json` | Record of the first-run upgrade or new install |

The Config folder button opens the folder in Explorer. Edit projects and
Reload projects affect only project profiles. Use the Documentation tab
to apply whitelist/limit changes immediately; the values are written to
`gateways.json` and enabled documentation gateways are restarted.
For manual edits to `settings.json` or `gateways.json`, close the console,
edit the files and restart. All three proxy processes receive one validated
network configuration snapshot so individual restarts cannot silently
switch to different addresses. Invalid configuration stops startup; there
is no fallback to permissive settings.

The example files in `config/` are tracked in Git. Actual configuration
files and the entire `data/` directory are ignored by Git, as is the
legacy `qwen_exchange.json`. The synchronization UI rejects project roots inside the installation or
containing it, to protect configuration and host backups. Keep a separate
clone if you want an agent to work on this tool.

### Upgrade from v0.6 and earlier

Close the old console first, then update the source without removing your
old local project JSON. On the first launch, Agent Airlock detects a legacy
`qwen_exchange.json` in the application folder and migrates:

- project profiles from that file to `config/projects.json`;
- theme, autostart and worker-console preferences to `config/settings.json`;
- the previous whitelist and documentation limits to `config/gateways.json`;
- baseline state and backup directories from `%USERPROFILE%\QwenExchange`
  to `data/state` and `data/backups`.

The migration copies (does not move or delete) the old files. Existing
portable settings and data are never overwritten. The migration record
prevents re-importing obsolete data on subsequent launches. If an existing
portable state/backup directory is encountered, it is retained and noted
in the migration record; any old data remains available at its old path.
A large backup directory can require substantial extra disk space and
first-launch copying time. If copying is interrupted, the original remains
intact, an incomplete directory is not published as usable data, and the
next launch can retry. If migration reports an error, resolve it before
starting development. Review the new settings before deleting any old
files manually.

If you have previously modified the hardcoded model or IP/port constants
in your own source, migrate those values manually into `gateways.json`
before running agents. The migration uses the previous stock network
defaults; it cannot infer arbitrary edits to Python source.

## Quick start

1. Clone the repository to a trusted local folder on HOST, outside any
   guest-synchronized project. Updating from an earlier version? Close
   Agent Airlock and any manually running proxy, then update the source
   files; retain the old project JSON for automatic migration. The
   application manages its own proxy processes.
2. New installations: copy `config/projects.example.json` to
   `config/projects.json` and edit the VM name, host/guest project paths
   and independent exclusion rules. The example uses
   `C:\projects\ExampleProject` on both sides. Optionally copy the two
   other `*.example.json` files to their non-example names and customize.
   Missing settings/gateways files are generated on the first new install.
   Your actual project configuration is ignored by Git; do not commit it.
3. From a normal (NOT elevated) PowerShell in that folder:

   ```powershell
   python agent_airlock.py
   ```

4. Select a project and click Compare. The two sides are compared by SHA-256,
   recursively. The VM folder may be absent on the first transfer.
   The first operation prompts for UAC and the guest account credentials.
   Subsequent transfers reuse the same elevated worker and PowerShell session.
   Closing the app closes the worker and session; a VM restart may trigger
   a new guest login. No credentials are saved on disk.
   Give ONLY VM credentials, not your HOST account password.
   The worker console is hidden by default. Windows PowerShell 5.1 still
   presents its native credential dialog; UAC is also still visible. If
   your system is configured for console-based credential prompting, set
   "show_worker_console": true in your local JSON and restart Agent Airlock.

5. Review the list:

   | Symbol | Direction |
   | --- | --- |
   | → | Host to VM |
   | ← | VM to host |
   | = | Identical content |
   | ≠ | Conflict, uncertain direction, or manually unmarked |

   A common hash baseline, where available, determines which side changed.
   If no baseline exists, dates more than two seconds apart suggest a
   direction; differences with similar dates remain unassigned.
   Files present on only one side are marked for copying to the other.
   No file is ever deleted, so unmark a missing file if you do not want it
   recreated. Use Ctrl/Shift to select multiple rows, then right-click to
   unmark them, change direction, or restore the original calculated
   direction (each selected file restores its own value). Directions without a source file are
   not actionable. Identical files can be manually re-marked for copying
   (useful for repairing timestamps). Double-click to inspect a text diff;
   large/binary files show hashes instead.

   Last modification times are explicitly transferred as UTC milliseconds,
   in both directions. Identical content with different dates is still
   shown as "="; enable that filter to inspect its dates. To repair old
   1980 dates on the guest, manually mark the affected identical files
   Host to VM, then synchronize only the desired visible arrows.

6. The four Show / synchronize filters control both visibility and which
   arrows are copied. E.g. turn off Host to VM to retrieve changes only.
   Identical files are hidden by default. Conflict/unmarked rows never copy.
   Synchronize displays a directional count and byte total and asks for
   confirmation. It rechecks the selected files on both sides; a changed
   file causes the operation to stop. Stop the agent before transferring.
   Host overwrites are backed up in `data/backups/`.
   After a successful copy, the console automatically compares both sides
   again and checks the expected SHA-256 of every transferred file on both
   sides. It updates the baseline only on equal, verified files and refreshes
   the list. The filters remain set; conflicts are shown if verification
   fails. A new comparison resets manual directions and computes new
   recommendations. No atomic multi-file transaction or project lock exists.

## Appearance and proxy

The console defaults to dark mode. Use the top-right button to switch
themes. Preferences are saved in `config/settings.json`. Native Windows
dialogs/title bar may use the system appearance.

A permanent hardware strip above the tabs samples the HOST once per second
in a background thread. CPU uses Windows system-time counters and RAM
uses physical memory status (used/total in GiB). GPU uses Windows WDDM
engine counters across all processes: the busiest engine (across adapters)
is reported, with per-process utilization combined for the same engine.
Dedicated GPU memory is the total used across adapters, not shared system
RAM, and is displayed in GiB without a capacity estimate. A dash means a
counter is unavailable or warming up, not zero utilization. GPU telemetry
depends on driver/counter support; readings are approximate and may differ
from Task Manager. No vendor tools or extra packages are required.

The Python entry point is `agent_airlock.py`. The config and data folders
are portable, so you can back up or relocate the full installation after
closing the console. Project paths are absolute and may need editing after
relocation.

The Proxy monitor tab shows chat activity, elapsed time, time to first
streamed token when detected, the last completion token count and estimated
generation speed when Ollama returns usage data, and an event log. A dash
means the measurement was unavailable. The speed estimate is based on
elapsed streaming time, not Ollama's native evaluation timer. A local
TCP probe indicates whether the Ollama port is reachable; this is not a
model-readiness test. Counters/logs are in memory for the console session.
No prompts, generated content, request bodies or source paths are logged.

The bundled proxy is launched as a separate non-admin child and normally
starts with the application. Start/Stop/Restart controls are available.
Stopping or closing interrupts an in-flight inference request; Ollama
itself remains running. A parent-only stdin pipe ensures the child exits
if its parent is closed unexpectedly. The console never kills another
proxy that it did not launch. If binding fails, check that the internal virtual switch is
available and that a manually started proxy is not still using the port.

The gateway accepts requests only from the configured guest address and
fixed inference model. Existing Hyper-V ACLs, firewall rules and Ollama
loopback settings must remain in place. The inference proxy is a
single-request gateway;
there is no new VM-reachable management endpoint. An idle gateway does
not prove OpenCode is idle (it may be compiling/testing).

## Documentation gateways

The Documentation tab manages two separate non-admin child processes:

- `10.77.77.1:11436/mcp`: Microsoft Learn remote MCP reverse proxy
- `10.77.77.1:11437/mcp`: Local read-only web documentation MCP


The existing Ollama proxy remains on 11435, unchanged.

Each documentation service can be enabled, stopped, or restarted
independently. Stop both disables documentation access without affecting
inference or synchronization. The enabled state, host allowlist and limits
are saved in `config/settings.json` (enabled states) and
`config/gateways.json` (whitelist and limits). Apply settings restarts
both enabled services. Logs show tool calls, query/URL,
status, bytes and duration, in memory only (up to 300 rows). They are not
a packet capture or a complete record of protocol metadata.

The Learn service forwards MCP JSON-RPC to the fixed, verified HTTPS
endpoint https://learn.microsoft.com/api/mcp, including Streamable HTTP
and Server-Sent Events, with concurrent requests for streams and tools.
It allows the three documented Microsoft search/fetch tools. No OAuth,
cookies, arbitrary upstream endpoints or client-supplied Authorization.
The web service exposes documentation_fetch(url) through MCP: it retrieves
a page by URL, follows up to four validated redirects, and extracts readable
text. It does not expose a generic HTTP/HTTPS proxy, browser or search engine.
By default the exact allowed hosts are cppreference.com, en.cppreference.com,
www.cppreference.com, learn.microsoft.com and cmake.org. Subdomains are not
implicitly allowed. Only HTTPS on port 443 is permitted.

Default limits: 10 tool calls per minute per service, 8 KiB request body,
512 KiB upstream response, 500-character Learn search query, 2048-character
URL, and 18000 characters of extracted web text. Control messages have a
separate 60/minute limit. Concurrent request limits are 4 for Learn and 2
for web; streams are bounded to 5 minutes, with a 45-second upstream socket
timeout. Requests are forwarded automatically (no per-request approval).
Direct IP literals, localhost, private/special IP destinations, credentials,
CONNECT and non-whitelisted destinations are rejected. DNS answers are
validated and the checked numeric address is used for connection, while
TLS validates the original hostname. A redirect is checked again.

These controls limit destinations, frequency and size, not the meaning of
requests. The agent can disclose VM project information within allowed
queries/URLs or permitted MCP protocol metadata. Treat retrieved content
as untrusted and do not keep secrets in the VM. Public endpoints may change,
deny requests, return oversized responses, or require new MCP features.
The implementation is not a hardened public-facing proxy. Do not bind it
to a LAN interface, grant broad firewall access, or enable IP forwarding.

### Setup with OpenCode v2.6.7

1. Start Ollama on HOST and configure the guest agent to use the inference
   base URL http://10.77.77.1:11435/v1 with the selected model. Start the
   console normally and check all three listeners are running.
2. On HOST, add narrow inbound TCP firewall rules covering 11436/11437,
   local address 10.77.77.1, remote address 10.77.77.2, and the HOST internal vEthernet interface.
   Add matching guest outbound Hyper-V extended ACL allows on the
   Development adapter, at higher precedence than its existing block.
   Inspect the existing ACL weights and directions before changing them.
   Do not relax any other network rules or connect a maintenance adapter.
3. In the VM, merge the included opencode_mcp_snippet.json into your existing
   OpenCode configuration (NOT Agent Airlock config files). Update the
   snippet URLs if using non-default network settings. Keep the Ollama
   provider and other settings. V2 uses mcp.servers. Start a new OpenCode
   process and run 'opencode mcp list' to check both servers connect.
4. Let the agent use the exposed documentation tools only; update the
   existing AGENTS.md web restriction to permit those tools explicitly,
   but still forbid arbitrary network access and sending private data.
   Test a Learn search for an HLSL API and a known cppreference page.
   Check the Documentation tab log. Test a non-whitelisted URL and a
   localhost URL; both must be rejected.
5. Verify the VM still cannot reach the wider Internet, LAN or host
   services outside the intended gateway ports. Keep the maintenance adapter detached
   whenever the agent is running.

## Exclusions

These are entirely independent of .gitignore. Both directions use the same
case-insensitive rules. .git is always excluded, including submodule files.
.gitignore is an ordinary file and is copied if not explicitly excluded.

This is a deliberately limited gitignore-like pattern language:

| Pattern | Meaning |
| --- | --- |
| `build/` | Directory named build at any depth |
| `/build/` | Root build directory only |
| `assets/temp/` | Path relative to project root |
| `*.obj` | Any matching file or directory name |
| `**/generated/` | Generated directories anywhere |
| `?` | Any one non-slash character |
| `# comment` | Ignored |


No negation rules (`!`), character classes (`[...]`), or backslash escaping.
Use forward slashes inside exclusions, even on Windows.
Do not place the exchange tool inside a repository sent to the VM.
Edit projects and Reload projects are available in the GUI.

## Limits and precautions

This is an initial implementation, not a hardened file transfer sandbox.
The persistent elevated helper uses local archive transfers with guest-only
credentials; the review and host project writes are non-admin. Compare
downloads a complete included guest snapshot to a temporary host folder
(for hashing and diffs). Synchronize obtains a fresh snapshot and checks
the marked files, then sends only the selected host files and applies only
the selected guest files. Large projects may need significant temporary
disk space and time; this release does not implement metadata-only scanning.
There is no lock on either project, and the operation is not transactional:
if later operations fail, previous copies may have succeeded. Changes made
after the recheck can still race with a copy.
A random local named pipe allows only the initiating Windows account and
denies network logons. The worker accepts fixed send/retrieve/close operations,
not arbitrary host commands or host file paths. Its temporary archives are
kept in an administrator-only folder and removed on normal exit. If the worker
is killed abruptly, an `AgentAirlock-*` folder may remain under ProgramData (earlier releases
used `QwenExchange-*`).
The tool rejects incoming unsafe Windows names, case-insensitive duplicate
file paths, symlink archive members and host reparse points. Host/guest
reparse points in included files or directories stop the transfer; exclude
them explicitly or keep those files in a normal local directory. Cloud-only
OneDrive placeholders may be reparse points. Archive maximum 20 GiB
uncompressed, 2 GiB per file, 100000 files; adjust constants if needed.
Guest files can change while packing: stop the agent before transferring
for a consistent result. Do not automatically execute imported code,
scripts or binaries. Review changes, including build scripts.
Keep source backups/version control; this tool does not replace Git.
Never enable shared host drives or guest Internet while the agent is running.

## Testing

Run `python -m unittest -v` for the included tests.
They cover filtering, independent .gitignore, ZIP path validation,
round trip, conflict detection, stale preview, reparse points, partial pipe I/O,
connection reuse, transfer errors, bidirectional comparison, direction filters,
manual marking, timestamp fallback, timestamp preservation,
re-copying identical files, selected packaging, stale rechecks,
restoring directions, and post-copy verification. Proxy tests exercise
streaming through a real local mock upstream, request restrictions, bounded
metrics parsing and parent-pipe shutdown.
Documentation tests cover hostname/IP validation, DNS pinning, redirect
validation, bounded reads, RPC validation, local MCP negotiation, limits,
fixed upstream destination and concurrent SSE handling.
Hardware tests cover CPU deltas, GPU engine aggregation, dedicated adapter
memory, and unavailable/invalid samples. Configuration tests cover migration
from old settings, preservation of old files, interrupted migration,
existing data, fresh installations, invalid configurations and passing
custom network snapshots to both proxies. The Python core and loopback
proxies were tested under Linux. The updated Windows telemetry, GUI and
hidden elevated worker require verification on a Windows HOST. Recheck
all gateway connections and the deny-all isolation after installation.
Start with a disposable project before using your real repository.

### Host controls (Control tab)

- **Refresh** reads the configured VM's state and assigned RAM via the existing
  elevated transfer worker; the first connection may request UAC but does not
  ask for guest credentials. When the worker is already connected, opening the
  tab also refreshes. Use Refresh after making VM changes in Hyper-V Manager.
- **Start / Resume** starts an off or saved VM, or resumes a paused VM.
- **Save (release RAM)** saves the guest execution state to disk, freeing its
  assigned RAM. It suspends any active guest work until restored. **Pause**
  suspends execution without freeing RAM. Save/restore may take time.
- VM operations and file transfers cannot run concurrently in Airlock.
  The worker accepts only fixed lifecycle operations on the configured VM.

The runtime launchers start independent, normal-user host consoles; they are
not elevated or started automatically. By default Strata runs
`strata launch` and Ollama runs `ollama.exe serve` (bound to the configured
host loopback Ollama port). Use **Edit runtime commands** to create/edit the
local, ignored `config/runtimes.json`. Commands are JSON argument arrays
(the first entry must resolve to a Windows .exe, .cmd or .bat), with an
optional absolute `cwd`. Environment-variable references such as
`%LOCALAPPDATA%` are expanded. Batch launchers run through the system cmd.exe
with quoted arguments; shell expansion/control characters and double quotes
in the expanded arguments are not supported. An existing default
`strata.exe` entry falls back to `strata` if the executable is not found.
If Strata is not on Airlock's PATH, use its full path, for example:

    "Strata": {
      "command": ["%LOCALAPPDATA%/Strata/terminal/current/bin/strata.cmd", "launch"]
    }

The settings are read again each time a launcher is used. Restart Airlock
after changing PATH so that it inherits the updated environment.

For a standalone llama.cpp server, fill in its command, for example:

    "llama.cpp": {
      "command": ["D:/llama.cpp/llama-server.exe", "-m", "D:/models/model.gguf",
                  "--host", "127.0.0.1", "--port", "8080"]
    }

Replace paths and parameters with the ones for your installed model/runtime.
Stop a runtime in its own console (Ctrl+C or the runtime's documented exit
command); Airlock does not terminate external or detached processes. The
launcher PID is not an API-readiness or model-loaded indicator. Closing Airlock
leaves runtime consoles running. Avoid starting another server if the desired
runtime is already running outside Airlock.

These buttons are launchers only: they do not switch inference gateway
routing, protocol, authentication or model configuration, and do not change
Hyper-V ACLs or firewall rules. Keep inference endpoints bound to loopback.
