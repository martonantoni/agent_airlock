"""Small, local-only Agent Airlock inference gateway. Run as a non-admin on the host."""
import argparse
import http.client
import json
import socket
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from airlock_config import DEFAULT_NETWORK, UPSTREAM, load_gateways, validate_network

BIND = DEFAULT_NETWORK["host_ip"]
PORT = DEFAULT_NETWORK["inference_port"]
CLIENT = DEFAULT_NETWORK["guest_ip"]
MODEL = DEFAULT_NETWORK["model"]
UPSTREAM_PORT = DEFAULT_NETWORK["ollama_port"]
MAX_BODY = 16 * 1024 * 1024

MANAGED = False

def emit(event, **fields):
    # Only fixed event names and numeric metrics are sent to the parent.
    if MANAGED:
        try:
            print(json.dumps({"event": event, **fields}), flush=True)
        except (OSError, ValueError):
            pass

class ResponseMetrics:
    """Observe bounded SSE/JSON metadata without altering the forwarded bytes."""
    LIMIT = 1024 * 1024

    def __init__(self, streaming, started):
        self.streaming = streaming
        self.started = started
        self.first = None
        self.usage = {}
        self.buffer = bytearray()
        self.overflow = False
        self.done = False
        self.api_error = False

    def observe(self, data):
        if not isinstance(data, dict):
            return
        if data.get("error"):
            self.api_error = True
        usage = data.get("usage")
        if isinstance(usage, dict):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = usage.get(key)
                if type(value) is int and 0 <= value <= 10**9:
                    self.usage[key] = value
        if self.streaming and self.first is None:
            choices = data.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    delta = choice.get("delta") if isinstance(choice, dict) else None
                    if isinstance(delta, dict) and any(delta.get(k) for k in
                            ("content", "reasoning", "reasoning_content", "tool_calls", "function_call")):
                        self.first = time.monotonic() - self.started
                        emit("first_token", seconds=round(self.first, 3))
                        break

    def parse(self, raw):
        if raw.strip() == b"[DONE]":
            self.done = True
            return
        try:
            self.observe(json.loads(raw))
        except (ValueError, UnicodeError, RecursionError):
            pass

    def feed(self, chunk):
        if not self.streaming:
            if not self.overflow and len(self.buffer) + len(chunk) <= self.LIMIT:
                self.buffer.extend(chunk)
            else:
                self.buffer.clear()
                self.overflow = True
            return
        for part in chunk.splitlines(keepends=True):
            if not self.overflow and len(self.buffer) + len(part) <= self.LIMIT:
                self.buffer.extend(part)
            else:
                self.buffer.clear()
                self.overflow = True
            if part.endswith(b"\n"):
                if not self.overflow and self.buffer.startswith(b"data:"):
                    self.parse(self.buffer[5:].strip())
                self.buffer.clear()
                self.overflow = False

    def finish(self):
        if not self.streaming and not self.overflow:
            self.parse(self.buffer)
        elif self.streaming and not self.overflow and self.buffer.startswith(b"data:"):
            self.parse(self.buffer[5:].strip())
        self.buffer.clear()
        elapsed = time.monotonic() - self.started
        fields = {"seconds": round(elapsed, 3), **self.usage}
        if self.first is not None:
            fields["first_token"] = round(self.first, 3)
            tokens = self.usage.get("completion_tokens")
            if tokens is not None and elapsed - self.first > 0.05:
                fields["tokens_per_second"] = round(tokens / (elapsed-self.first), 2)
        return fields


class Gateway(HTTPServer):
    # One request at a time; don't spawn unbounded threads on the host.
    request_queue_size = 8
    # Windows SO_REUSEADDR can permit multiple listeners on the same address.
    # Bind exclusively so we don't take over a manually started proxy.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request, client_address):
        allowed = client_address[0] == CLIENT
        if not allowed:
            emit("rejected", status=403)
        return allowed

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(20)
        return sock, address


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "AgentAirlockGateway/1"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Do not log prompts or client-supplied paths.
        pass

    def reply(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def error(self, status, message):
        emit("rejected", status=status)
        self.reply(status, {"error": {"message": message,
                                      "type": "gateway_error"}})

    def do_GET(self):
        item = {"id": MODEL, "object": "model",
                "created": 0, "owned_by": "local"}
        if self.path == "/v1/models":
            self.reply(200, {"object": "list", "data": [item]})
            emit("discovery")
        elif self.path == "/v1/models/" + MODEL:
            self.reply(200, item)
            emit("discovery")
        else:
            self.error(403, "Endpoint not allowed")

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.error(403, "Endpoint not allowed")
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            self.error(400, "A single Content-Length is required")
            return
        if not lengths[0].isascii() or not lengths[0].isdigit():
            self.error(400, "Invalid Content-Length")
            return
        try:
            size = int(lengths[0])
            if not 0 < size <= MAX_BODY:
                self.error(413, "Request too large or empty")
                return
            raw = self.rfile.read(size)
            if len(raw) != size:
                self.error(400, "Incomplete body")
                return
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("model") != MODEL:
                self.error(403, "Only the configured local model is allowed")
                return
            messages = data.get("messages")
            if not isinstance(messages, list):
                self.error(400, "messages must be a list")
                return
            # This gateway is text-only; reject image/audio/URL content parts.
            for message in messages:
                if not isinstance(message, dict):
                    self.error(400, "Invalid message")
                    return
                content = message.get("content")
                if isinstance(content, list):
                    if any(not isinstance(part, dict)
                           or part.get("type") != "text"
                           or not isinstance(part.get("text"), str)
                           for part in content):
                        self.error(403, "Only text content is allowed")
                        return
                elif content is not None and not isinstance(content, str):
                    self.error(400, "Invalid message content")
                    return
            body = json.dumps(data, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError, socket.timeout):
            self.error(400, "Invalid JSON request")
            return

        # Fixed destination, fixed method, fixed endpoint. No client headers,
        # redirects, URLs or credentials are forwarded.
        started = time.monotonic()
        emit("request_started")
        upstream = http.client.HTTPConnection(UPSTREAM, UPSTREAM_PORT, timeout=600)
        try:
            upstream.request("POST", "/v1/chat/completions", body=body,
                             headers={"Content-Type": "application/json"})
            response = upstream.getresponse()
        except (OSError, http.client.HTTPException):
            upstream.close()
            try:
                self.reply(502, {"error": {"message": "Local Ollama is unavailable", "type": "gateway_error"}})
            except OSError:
                pass
            emit("request_finished", status=502, ok=False, seconds=round(time.monotonic()-started, 3))
            return

        mime = response.getheader("Content-Type", "").lower()
        metrics = ResponseMetrics(mime.startswith("text/event-stream"), started)
        ok = False
        try:
            self.send_response(response.status)
            mime = response.getheader("Content-Type", "").lower()
            self.send_header("Content-Type", "text/event-stream"
                             if mime.startswith("text/event-stream")
                             else "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            # read1 forwards available data without waiting to fill a buffer.
            # HTTP/1.0 close framing avoids forwarding upstream chunk headers.
            while chunk := response.read1(8192):
                self.wfile.write(chunk)
                self.wfile.flush()
                if MANAGED:
                    metrics.feed(chunk)
            ok = 200 <= response.status < 300
        except (OSError, http.client.HTTPException):
            # Client disconnected or upstream stopped mid-response.
            pass
        finally:
            upstream.close()
            if MANAGED:
                fields = metrics.finish()
                emit("request_finished", status=response.status,
                     ok=ok and not metrics.api_error and (not metrics.streaming or metrics.done), **fields)


def run_server(managed):
    global MANAGED
    MANAGED = managed
    if MANAGED:
        # EOF of the parent's private stdin pipe stops this process, even if
        # the GUI crashes. No network request can access this pipe.
        def watch_parent():
            try:
                sys.stdin.buffer.read()
            finally:
                os._exit(0)
        threading.Thread(target=watch_parent, daemon=True).start()
    try:
        # Do not silently relax the fixed bind/client/model on failure.
        with Gateway((BIND, PORT), Handler) as server:
            if MANAGED:
                emit("ready")
            else:
                print(f"Agent Airlock gateway on http://{BIND}:{PORT}/v1", flush=True)
                print(f"Allowed client: {CLIENT}; model: {MODEL}", flush=True)
                print("Ctrl+C to stop.", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError:
        if MANAGED:
            emit("bind_failed")
        else:
            raise

def main(argv=None):
    global BIND, CLIENT, PORT, MODEL, UPSTREAM_PORT, MANAGED
    p=argparse.ArgumentParser()
    p.add_argument("--managed", action="store_true")
    p.add_argument("--network", help="Validated host-side configuration snapshot")
    args=p.parse_args(argv)
    MANAGED=args.managed
    try:
        # Managed processes must use the GUI's already validated snapshot.
        # Manual host-side runs load the portable configuration.
        if args.managed and args.network is None:
            raise ValueError("Managed inference gateway requires network configuration")
        n=validate_network(json.loads(args.network)) if args.network is not None else load_gateways()["network"]
        BIND, CLIENT, PORT, MODEL, UPSTREAM_PORT = (
            n["host_ip"], n["guest_ip"], n["inference_port"], n["model"], n["ollama_port"])
    except (ValueError, OSError):
        if MANAGED:
            emit("config_failed")
            return
        raise
    run_server(args.managed)

if __name__ == "__main__":
    main()
