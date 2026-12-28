"""Bounded Microsoft Learn reverse proxy and read-only web documentation MCP.
No generic proxying, credentials, local file access, or CONNECT tunnelling.
Run as a non-admin child of the host console.
"""
import argparse
from collections import deque
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import uuid
from html.parser import HTMLParser
from urllib.parse import urlsplit, urljoin, quote

from inference_proxy import BIND, CLIENT

PORTS = {"learn": 11436, "web": 11437}
LEARN_URL = "https://learn.microsoft.com/api/mcp"
DEFAULT_HOSTS = ["cppreference.com", "en.cppreference.com", "www.cppreference.com",
                 "learn.microsoft.com", "cmake.org"]
DEFAULTS = {"hosts": DEFAULT_HOSTS, "rate": 10, "request_kib": 8, "response_kib": 512}
MAX_URL = 2048
MAX_TEXT = 18000
MAX_QUERY = 500
TIMEOUT = 45
STREAM_DEADLINE = 300
TLS = ssl.create_default_context()
LEGACY_VERSIONS = {"2025-03-26", "2025-06-18", "2025-11-25"}
TOOLS = {"microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search"}
LIFECYCLE = {"initialize", "notifications/initialized", "notifications/cancelled",
             "server/discover", "ping", "tools/list", "resources/list",
             "resources/templates/list", "prompts/list", "subscriptions/listen"}
EVENT_LOCK = threading.Lock()
MANAGED = False

class Refused(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

def emit(event, **fields):
    if MANAGED:
        try:
            with EVENT_LOCK:
                print(json.dumps({"event": event, **fields}, ensure_ascii=True), flush=True)
        except (OSError, ValueError):
            pass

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

def settings(raw):
    if not isinstance(raw, dict):
        raise Refused("Settings must be an object")
    result = DEFAULTS.copy()
    h = raw.get("hosts", DEFAULT_HOSTS)
    if not isinstance(h, list) or not 1<=len(h)<=50:
        raise Refused("Enter 1–50 exact hostnames")
    result["hosts"] = sorted(set(hostname(v.strip()) if isinstance(v,str) else hostname(v) for v in h))
    for key,lo,hi in (("rate",1,60),("request_kib",1,32),("response_kib",16,2048)):
        value=raw.get(key,DEFAULTS[key])
        if type(value) is not int or not lo<=value<=hi:
            raise Refused(f"{key} must be {lo}–{hi}")
        result[key]=value
    return result

def validate_url(url, hosts):
    if not isinstance(url,str) or not 0<len(url)<=MAX_URL:
        raise Refused("URL too long or missing")
    if any(ord(c)<33 or ord(c)==127 or c=="\\" for c in url):
        raise Refused("Invalid character in URL")
    try:
        p = urlsplit(url)
        if p.scheme.lower()!="https" or not p.netloc or p.username is not None or p.password is not None:
            raise Refused("Only credential-free HTTPS URLs are allowed")
        host=hostname(p.hostname)
        if host not in hosts or p.port not in (None,443):
            raise Refused("Destination not whitelisted",403)
        if p.netloc.lower() not in (host,host+":443"):
            raise Refused("Invalid URL authority")
    except (ValueError,TypeError) as e:
        if isinstance(e,Refused):raise
        raise Refused("Invalid URL") from e
    path=quote(p.path or "/",safe="/%:@!$&'()*+,;=-._~")
    if p.query:path+="?"+quote(p.query,safe="/?%:@!$&'()*+,;=-._~")
    if len(path)>MAX_URL*3:
        raise Refused("Encoded URL too long")
    return host,path

def public_ip(value):
    try:
        ip=ipaddress.ip_address(value)
        if isinstance(ip,ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:ip=ip.ipv4_mapped
            elif ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("64:ff9b:1::/48"):
                return False
        return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local or ip.is_unspecified)
    except ValueError:
        return False

def resolve_public(host):
    host=hostname(host)
    entries=socket.getaddrinfo(host,443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not entries or any(not public_ip(e[4][0]) for e in entries):
        raise Refused("DNS returned a non-public address",403)
    return entries

class PinnedHTTPS(http.client.HTTPSConnection):
    """Connect only to addresses from the validated DNS lookup; TLS uses DNS name."""
    def connect(self):
        records=resolve_public(self.host)
        last=None
        for family,kind,proto,_,addr in records:
            sock=socket.socket(family,kind,proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(addr)
                self.sock=self._context.wrap_socket(sock,server_hostname=self.host)
                return
            except OSError as e:
                last=e
                sock.close()
        raise OSError("Could not establish verified HTTPS connection") from last

def https_request(host,path,method="GET",body=None,headers=None):
    conn=PinnedHTTPS(host,443,timeout=TIMEOUT,context=TLS)
    # Do not use global proxy environment variables, cookies, or browser credentials.
    base={"Accept-Encoding":"identity","User-Agent":"AgentAirlock-Documentation/0.6",
          "Connection":"close"}
    base.update(headers or {})
    try:
        conn.request(method,path,body=body,headers=base)
        return conn,conn.getresponse()
    except Exception:
        conn.close()
        raise

def read_bounded(response,limit,deadline):
    length=response.getheader("Content-Length")
    if length is not None and (not length.isascii() or not length.isdecimal() or int(length)>limit):
        raise Refused("Response exceeds size limit",502)
    data=bytearray()
    while True:
        if time.monotonic()>deadline:raise Refused("Response timed out",504)
        block=response.read1(min(8192,limit+1-len(data)))
        if not block:break
        data.extend(block)
        if len(data)>limit:raise Refused("Response exceeds size limit",502)
    return bytes(data)

class TextPage(HTMLParser):
    SKIP={"script","style","noscript","svg","nav","footer","header","template"}
    BREAK={"p","div","section","li","tr","h1","h2","h3","h4","br","pre","dt","dd"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skipped=[]
        self.parts=[]
        self.pre=0
    def handle_starttag(self,tag,attrs):
        if tag in self.SKIP:
            self.skipped.append(tag)
            return
        if self.skipped:return
        if tag in self.BREAK:self.parts.append("\n")
        if tag in ("td","th"):self.parts.append(" | ")
        if tag=="pre":self.pre+=1
    def handle_endtag(self,tag):
        if self.skipped:
            if tag==self.skipped[-1]:self.skipped.pop()
            return
        if tag in self.BREAK:self.parts.append("\n")
        if tag=="pre":self.pre=max(0,self.pre-1)
    def handle_data(self,data):
        if not self.skipped:
            self.parts.append(data if self.pre else re.sub(r"\s+"," ",data))
    def text(self):
        return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)*","\n\n","".join(self.parts)).strip()

def fetch_doc(url, cfg):
    current=url
    deadline=time.monotonic()+120
    limit=cfg["response_kib"]*1024
    for _ in range(5):
        host,path=validate_url(current,cfg["hosts"])
        conn,response=https_request(host,path,headers={"Accept":"text/html,text/plain,text/markdown,application/json"})
        try:
            if response.status in (301,302,303,307,308):
                location=response.getheader("Location")
                if not location:raise Refused("Redirect missing location",502)
                current=urljoin("https://"+host+path,location)
                validate_url(current,cfg["hosts"]) # Never connect until revalidated.
                continue
            if response.status!=200:raise Refused(f"Documentation returned HTTP {response.status}",502)
            mime=response.getheader("Content-Type","").split(";",1)[0].strip().lower()
            if mime not in ("text/html","application/xhtml+xml","text/plain","text/markdown","application/json"):
                raise Refused("Only textual documentation is allowed",415)
            if response.getheader("Content-Encoding","identity").lower()!="identity":
                raise Refused("Compressed response not accepted",502)
            raw=read_bounded(response,limit,deadline)
            text=raw.decode("utf-8",errors="replace")
            if mime in ("text/html","application/xhtml+xml"):
                page=TextPage();page.feed(text);page.close();text=page.text()
            text="Source: https://"+host+path+"\n\n"+text
            if len(text)>MAX_TEXT:text=text[:MAX_TEXT]+"\n\n[Documentation truncated to limit context use.]"
            return text,len(raw)
        finally:
            response.close();conn.close()
    raise Refused("Too many redirects",502)

def unique_object(pairs):
    result={}
    for k,v in pairs:
        if k in result:raise Refused("Duplicate JSON key")
        result[k]=v
    return result

def parse_rpc(raw):
    try:
        msg=json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                       parse_constant=lambda _: (_ for _ in ()).throw(Refused("Invalid JSON constant")))
    except (ValueError,UnicodeError,RecursionError) as e:
        raise Refused("Invalid JSON-RPC request") from e
    if not isinstance(msg,dict) or msg.get("jsonrpc")!="2.0" or not isinstance(msg.get("method"),str):
        raise Refused("Only individual JSON-RPC requests/notifications are allowed")
    if set(msg)-{"jsonrpc","id","method","params","_meta"}:
        raise Refused("Unknown JSON-RPC fields")
    if "id" in msg and not (type(msg["id"]) is int or isinstance(msg["id"],str) and len(msg["id"])<=128):
        raise Refused("Invalid request ID")
    if not isinstance(msg.get("params",{}),dict):
        raise Refused("Invalid RPC params")
    return msg

def tool_query(msg,learn):
    if msg["method"]!="tools/call":return ""
    p=msg.get("params",{})
    name=p.get("name")
    if not isinstance(name,str) or name not in (TOOLS if learn else {"documentation_fetch"}):
        raise Refused("Tool not allowed",403)
    if set(p)-{"name","arguments","_meta"}:
        raise Refused("Unknown tool call parameters")
    args=p.get("arguments")
    if not isinstance(args,dict):raise Refused("Missing tool arguments")
    if name in ("microsoft_docs_fetch","documentation_fetch"):
        if set(args)!={"url"} or not isinstance(args["url"],str):raise Refused("Expected one URL")
        if learn:validate_url(args["url"],{"learn.microsoft.com"})
        return args["url"]
    allowed={"query","language"} if name=="microsoft_code_sample_search" else {"query"}
    if set(args)-allowed or not isinstance(args.get("query"),str) or not 1<=len(args["query"])<=MAX_QUERY:
        raise Refused("Search query must be 1–500 characters")
    if "language" in args and (not isinstance(args["language"],str) or len(args["language"])>50):
        raise Refused("Invalid language")
    return args["query"]

class Rate:
    def __init__(self,n):
        self.n=n;self.q=deque();self.lock=threading.Lock()
    def allow(self):
        with self.lock:
            now=time.monotonic()
            while self.q and self.q[0]<=now-60:self.q.popleft()
            if len(self.q)>=self.n:return False
            self.q.append(now);return True

class Gateway(ThreadingHTTPServer):
    daemon_threads=True
    request_queue_size=8
    allow_reuse_address=os.name!="nt"
    def __init__(self,addr,kind,cfg,client=CLIENT):
        self.kind=kind;self.cfg=settings(cfg);self.client=client
        self.slots=threading.BoundedSemaphore(4 if kind=="learn" else 2)
        self.calls=Rate(self.cfg["rate"])
        self.control=Rate(60)
        super().__init__(addr,Handler)
    def server_bind(self):
        if os.name=="nt":
            self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        super().server_bind()
    def verify_request(self,request,address):
        return address[0]==self.client
    def get_request(self):
        sock,addr=super().get_request();sock.settimeout(15);return sock,addr
    def process_request(self,request,address):
        if not self.slots.acquire(False):
            try:request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:pass
            self.shutdown_request(request);return
        try:super().process_request(request,address)
        except Exception:
            self.slots.release();raise
    def process_request_thread(self,request,address):
        try:super().process_request_thread(request,address)
        finally:self.slots.release()
    def handle_error(self,request,address):
        emit("rejected",detail="Connection error",status=500)

class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.0"
    server_version="AgentAirlockDocs/0.6"
    sys_version=""
    def log_message(self,*a):pass
    def send_data(self,status,data=b"",mime="application/json",headers=None):
        self.send_response(status)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Connection","close")
        for key,value in (headers or {}).items():self.send_header(key,value)
        self.end_headers()
        if data:self.wfile.write(data)
    def json(self,status,obj):
        self.send_data(status,json.dumps(obj,ensure_ascii=True).encode())
    def error(self,status,message):
        self.json(status,{"jsonrpc":"2.0","error":{"code":-32000,"message":message},"id":None})
    def rpc(self,msg,result=None,error=None):
        obj={"jsonrpc":"2.0","id":msg.get("id")}
        if error:obj["error"]={"code":error[0],"message":error[1]}
        else:obj["result"]=result
        self.json(200,obj)
    def preflight(self):
        if self.path!="/mcp":raise Refused("Endpoint not allowed",403)
        expected=f"{self.server.server_address[0]}:{self.server.server_port}"
        if self.headers.get_all("Host",[])!=[expected]:
            raise Refused("Invalid Host header",403)
        origins=self.headers.get_all("Origin",[])
        if origins and origins!=["http://"+expected]:
            raise Refused("Invalid Origin",403)
        if self.headers.get("Transfer-Encoding") is not None:
            raise Refused("Transfer-Encoding not supported")
        lengths=self.headers.get_all("Content-Length",[])
        if len(lengths)>1 or lengths and (not lengths[0].isascii() or not lengths[0].isdecimal()):
            raise Refused("Invalid Content-Length")
        size=int(lengths[0]) if lengths else 0
        if size>self.server.cfg["request_kib"]*1024:
            raise Refused("Request body exceeds size limit",413)
        if self.command=="POST":
            if size==0:raise Refused("Missing request body")
            if self.headers.get("Content-Type","").split(";",1)[0].lower()!="application/json":
                raise Refused("Expected application/json",415)
        elif size:raise Refused("Unexpected request body")
        return size
    def do_GET(self):self.handle_gateway()
    def do_POST(self):self.handle_gateway()
    def do_DELETE(self):self.handle_gateway()
    def do_HEAD(self):self.send_data(405)
    def do_CONNECT(self):self.send_data(403)
    def do_PUT(self):self.send_data(405)
    def do_OPTIONS(self):self.send_data(405)
    def do_PATCH(self):self.send_data(405)
    def handle_gateway(self):
        label=self.command;started=time.monotonic();rid=uuid.uuid4().hex;admitted=False
        try:
            size=self.preflight()
            learn=self.server.kind=="learn"
            msg=None;query=""
            if size:
                body=self.rfile.read(size)
                if len(body)!=size:raise Refused("Incomplete body")
                msg=parse_rpc(body)
                method=msg["method"]
                if method!="tools/call" and method not in LIFECYCLE:
                    raise Refused("MCP method not permitted",403)
                query=tool_query(msg,learn)
                label=msg.get("params",{}).get("name",method) if method=="tools/call" else method
                if method.startswith("notifications/") and "id" in msg:
                    raise Refused("Notifications must not have a request ID")
                if not method.startswith("notifications/") and "id" not in msg:
                    raise Refused("Request ID required")
                if method=="tools/call":
                    if not learn:validate_url(query,self.server.cfg["hosts"])
                    if not self.server.calls.allow():raise Refused("Tool rate limit exceeded",429)
                elif not self.server.control.allow():raise Refused("Control rate limit exceeded",429)
            elif not self.server.control.allow():raise Refused("Control rate limit exceeded",429)
            admitted=True
            emit("request",detail=label,query=query,rid=rid)
            if learn:
                status,count=self.relay_learn(msg)
            else:
                status,count=self.local_web(msg,query)
            emit("finished",detail=label,status=status,bytes=count,seconds=round(time.monotonic()-started,3),rid=rid)
        except Refused as e:
            emit("rejected",detail=str(e),status=e.status,seconds=round(time.monotonic()-started,3),rid=rid if admitted else "")
            try:self.error(e.status,str(e))
            except OSError:pass
        except (OSError,http.client.HTTPException,ValueError,RecursionError):
            emit("rejected",detail="Connection or upstream error",status=502,rid=rid if admitted else "")
            try:self.error(502,"Documentation service unavailable")
            except OSError:pass
    def upstream_headers(self,msg):
        headers={"Accept":"application/json, text/event-stream"}
        for k in ("MCP-Protocol-Version","MCP-Session-Id","Last-Event-ID"):
            values=self.headers.get_all(k,[])
            if len(values)>1:raise Refused("Duplicate protocol header")
            if values:
                value=values[0]
                if not 1<=len(value)<=256 or any(not 32<=ord(c)<=126 for c in value):
                    raise Refused("Invalid protocol header")
                headers[k]=value
        if msg is not None:
            headers["Content-Type"]="application/json"
            headers["Mcp-Method"]=msg["method"]
            if msg["method"]=="tools/call":headers["Mcp-Name"]=msg["params"]["name"]
        return headers
    def relay_learn(self,msg):
        cfg=self.server.cfg
        body=json.dumps(msg,ensure_ascii=True,separators=(",",":")).encode() if msg is not None else None
        if body and len(body)>cfg["request_kib"]*1024:raise Refused("Encoded request exceeds size limit",413)
        host,path=validate_url(LEARN_URL,{"learn.microsoft.com"})
        conn,response=https_request(host,path,self.command,body,self.upstream_headers(msg))
        limit=cfg["response_kib"]*1024
        try:
            if 300<=response.status<400:raise Refused("MCP redirects are forbidden",502)
            if response.getheader("Content-Encoding","identity").lower()!="identity":raise Refused("Compressed MCP response not accepted",502)
            mime=response.getheader("Content-Type","application/json").split(";",1)[0].strip().lower()
            if mime not in ("application/json","text/event-stream","text/plain","application/problem+json") and response.status not in (202,204,405):
                raise Refused("Unexpected MCP response type",502)
            headers={}
            for key in ("MCP-Session-Id","MCP-Protocol-Version"):
                value=response.getheader(key)
                if value and len(value)<=256 and all(32<=ord(c)<=126 for c in value):headers[key]=value
            if mime!="text/event-stream":
                data=read_bounded(response,limit,time.monotonic()+120)
                self.send_data(response.status,data,mime,headers)
                return response.status,len(data)
            self.send_response(response.status)
            self.send_header("Content-Type","text/event-stream")
            self.send_header("Connection","close")
            self.send_header("Cache-Control","no-cache")
            for key,val in headers.items():self.send_header(key,val)
            self.end_headers()
            count=0;deadline=time.monotonic()+STREAM_DEADLINE
            # Once headers have gone out, an error must terminate the stream, not send a second response.
            try:
                while time.monotonic()<deadline:
                    chunk=response.read1(min(8192,limit+1-count))
                    if not chunk:return response.status,count
                    if count+len(chunk)>limit:break
                    self.wfile.write(chunk);self.wfile.flush();count+=len(chunk)
                return 502,count
            except (OSError,http.client.HTTPException):
                return 502,count
        finally:
            response.close();conn.close()
    def local_web(self,msg,query):
        if msg is None:self.send_data(405);return 405,0
        method=msg["method"]
        if method=="initialize":
            version=msg.get("params",{}).get("protocolVersion")
            if version not in LEGACY_VERSIONS:version="2025-11-25"
            self.rpc(msg,{"protocolVersion":version,"capabilities":{"tools":{}},
                          "serverInfo":{"name":"qwen-documentation","version":"0.6"}})
        elif method in ("notifications/initialized","notifications/cancelled"):
            self.send_data(202);return 202,0
        elif method=="ping":self.rpc(msg,{})
        elif method=="tools/list":
            self.rpc(msg,{"tools":[{"name":"documentation_fetch",
                  "description":"Fetch a public technical documentation page from an approved HTTPS website. Use an exact URL. No arbitrary web search or downloads.",
                  "inputSchema":{"type":"object","properties":{"url":{"type":"string","maxLength":MAX_URL}},"required":["url"],"additionalProperties":False},
                  "annotations":{"readOnlyHint":True,"destructiveHint":False,"openWorldHint":True}}]})
        elif method=="tools/call":
            try:
                text,count=fetch_doc(query,self.server.cfg)
                self.rpc(msg,{"content":[{"type":"text","text":text}]})
                return 200,count
            except (Refused,OSError,http.client.HTTPException) as e:
                text=str(e) if isinstance(e,Refused) else "Documentation connection failed"
                self.rpc(msg,{"content":[{"type":"text","text":text}],"isError":True})
                return 502,0
        else:self.rpc(msg,error=(-32601,"Method not found"))
        return 200,0

def main():
    global MANAGED
    p=argparse.ArgumentParser()
    p.add_argument("--managed",action="store_true",required=True)
    p.add_argument("--service",choices=PORTS,required=True)
    p.add_argument("--settings",required=True)
    args=p.parse_args()
    MANAGED=True
    def watch_parent():
        try:sys.stdin.buffer.read()
        finally:os._exit(0)
    threading.Thread(target=watch_parent,daemon=True).start()
    try:
        cfg=settings(json.loads(args.settings))
        with Gateway((BIND,PORTS[args.service]),args.service,cfg) as server:
            emit("ready")
            server.serve_forever()
    except (OSError,ValueError):
        emit("bind_failed")

if __name__=="__main__":
    main()
