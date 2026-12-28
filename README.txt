Qwen Development Console — version 0.5
================================

Run on DRAGON, not inside QwenDev. Python 3.12 and Tkinter only.
No third-party packages, no guest Python, no shared drive.
Documentation access requires two additional restricted host/VM network rules.

1. Extract the ZIP to a folder on DRAGON (e.g. your user folder).
   Updating from an earlier version? Close the app AND stop the manually
   running proxy (Ctrl+C in its original terminal). Copy these five Python
   files from the ZIP into the existing application folder:
       qwen_exchange.py, qwen_console_ui.py, qwen_proxy.py,
       qwen_docs_proxy.py, qwen_docs_ui.py
   Keep your existing qwen_exchange.json with your project profiles.
   The new console starts and stops its own proxy; do not launch a second
   proxy manually.
2. Edit qwen_exchange.json. The Ready profile assumes:
     E:\projects\Ready <-> C:\projects\Ready
   Review the default exclusions and adjust them for your project.
3. From a normal (NOT elevated) PowerShell in that folder:
     python qwen_exchange.py
4. Select a project and click Compare. The two sides are compared by SHA-256,
   recursively. The VM folder may be absent on the first transfer.
   The first operation prompts for UAC and the guest account credentials.
   Subsequent transfers reuse the same elevated worker and PowerShell session.
   Closing the app closes the worker and session; a VM restart may trigger
   a new guest login. No credentials are saved on disk.
   Give ONLY VM credentials, not your DRAGON account password.

5. Review the list:
     →   Host to VM
     ←   VM to host
     =   Identical content
     ≠   Conflict, uncertain direction, or manually unmarked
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
   Host overwrites are backed up in your user folder's QwenExchange/backups.
   After a successful copy, the console automatically compares both sides
   again and checks the expected SHA-256 of every transferred file on both
   sides. It updates the baseline only on equal, verified files and refreshes
   the list. The filters remain set; conflicts are shown if verification
   fails. A new comparison resets manual directions and computes new
   recommendations. No atomic multi-file transaction or project lock exists.

Appearance and proxy
--------------------
The console defaults to dark mode. Use the top-right button to switch
themes. Preferences (theme and proxy autostart) are saved separately in
your user folder's QwenExchange/console_settings.json; the project JSON
does not need to be changed. Native Windows dialogs/title bar may use the
system appearance.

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
proxy that it did not launch. If binding fails, check that QwenNet is
available and that a manually started proxy is not still using the port.

The listening address, permitted guest IP, model and allowed API endpoints
are unchanged. Existing Hyper-V ACLs, firewall rules and Ollama settings
must remain in place. Only add the two documentation port exceptions. The proxy uses its original single-request gateway;
there is no new VM-reachable management endpoint. An idle gateway does
not prove OpenCode is idle (it may be compiling/testing).

Documentation gateways (new in 0.5)
------------------------------------
The Documentation tab manages two separate non-admin child processes:
  10.77.77.1:11436/mcp  Microsoft Learn remote MCP reverse proxy
  10.77.77.1:11437/mcp  Local read-only web documentation MCP
The existing Ollama proxy remains on 11435, unchanged.

Each documentation service can be enabled, stopped, or restarted
independently. Stop both disables documentation access without affecting
inference or synchronization. The enabled state, host allowlist and limits
are saved to console_settings.json, not your existing project JSON. Apply
settings restarts both enabled services. Logs show tool calls, query/URL,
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

Setup with OpenCode v2.6.7:
1. Close OpenCode and the old console, replace the five Python files, then
   launch the new console normally. Check all three listeners are running.
2. On DRAGON, add narrow inbound TCP firewall rules covering 11436/11437,
   local address 10.77.77.1, remote address 10.77.77.2, QwenNet interface.
   Add matching guest outbound Hyper-V extended ACL allows on the
   Development adapter, at higher precedence than its existing block.
   Inspect the existing ACL weights and directions before changing them.
   Do not relax any other network rules or connect Maintenance.
3. In the VM, merge the included opencode_mcp_snippet.json into your existing
   OpenCode configuration (NOT qwen_exchange.json). Keep the Ollama
   provider and other settings. V2 uses mcp.servers. Start a new OpenCode
   process and run 'opencode mcp list' to check both servers connect.
4. Let the agent use the exposed documentation tools only; update the
   existing AGENTS.md web restriction to permit those tools explicitly,
   but still forbid arbitrary network access and sending private data.
   Test a Learn search for an HLSL API and a known cppreference page.
   Check the Documentation tab log. Test a non-whitelisted URL and a
   localhost URL; both must be rejected.
5. Verify the VM still cannot reach the wider Internet, LAN or host
   services outside the intended gateway ports. Keep Maintenance detached
   whenever the agent is running.

Exclusions
----------
These are entirely independent of .gitignore. Both directions use the same
case-insensitive rules. .git is always excluded, including submodule files.
.gitignore is an ordinary file and is copied if not explicitly excluded.

This is a deliberately limited gitignore-like pattern language:
  build/           directory named build at any depth
  /build/          root build directory only
  assets/temp/     path relative to project root
  *.obj            any matching file or directory name
  **/generated/    generated directories anywhere
  ?                any one non-slash character
  # comment        ignored
No negation rules (!), character classes ([...]), or backslash escaping.
Use forward slashes inside exclusions, even on Windows.
Do not place the exchange tool inside a repository sent to the VM.
Edit Config and Reload Config are available in the GUI.

Limits and precautions
----------------------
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
is killed abruptly, a QwenExchange-* folder may remain under ProgramData.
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
Never enable shared host drives or guest Internet for this tool.

Testing
-------
Run "python -m unittest -v" for the included tests.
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
The Python core and loopback proxies were tested under Linux; the updated
Tkinter UI, Windows lifecycle and Hyper-V transfer have not been tested
on DRAGON. Live Microsoft Learn and OpenCode interoperability require
verification on your VM.
Start with a disposable project before using your real repository.
