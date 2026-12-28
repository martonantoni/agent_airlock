import http.client
import json
import socket
import threading
import unittest
from unittest.mock import patch, Mock
import qwen_docs_proxy as d

class ValidationTests(unittest.TestCase):
    def test_exact_hostname_and_url(self):
        for bad in ("localhost","127.0.0.1","127.1","0x7f.0.0.1","::1","foo.local","foo.localhost","example.com.","*example.com"):
            with self.subTest(bad=bad), self.assertRaises(d.Refused):
                d.hostname(bad)
        self.assertEqual(d.validate_url("https://CPPREFERENCE.COM/w/cpp#x",d.DEFAULT_HOSTS),("cppreference.com","/w/cpp"))
        for bad in ("https://localhost/a","https://127.0.0.1","https://[::1]",
                    "https://cppreference.com.evil.test/","https://evil.test/?cppreference.com",
                    "https://cppreference.com@localhost/","https://cppreference.com:11434/",
                    "http://cppreference.com/","file:///C:/Windows","https://cppreference.com\\@evil.test/",
                    "https://cppreference.com\n/", "https://cppreference.com%2e/"):
            with self.subTest(bad=bad), self.assertRaises(d.Refused):
                d.validate_url(bad,d.DEFAULT_HOSTS)

    def test_resolved_private_and_special_addresses(self):
        for addr in ("127.0.0.1","10.77.77.1","192.168.1.1","172.16.0.1","169.254.1.2",
                     "100.64.0.1","0.0.0.0","224.0.0.1","::1","::ffff:127.0.0.1",
                     "fe80::1","fc00::1","64:ff9b::7f00:1","2002:7f00:1::","ff02::1"):
            with self.subTest(addr=addr):self.assertFalse(d.public_ip(addr))
        self.assertTrue(d.public_ip("8.8.8.8"))
        self.assertTrue(d.public_ip("2606:4700:4700::1111"))
        def address(ip):return (socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",(ip,443))
        with patch.object(socket,"getaddrinfo",return_value=[address("8.8.8.8"),address("127.0.0.1")]):
            with self.assertRaises(d.Refused):d.resolve_public("cppreference.com")

    def test_connect_uses_validated_numeric_address_and_tls_name(self):
        addr=(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,"",("8.8.8.8",443))
        sock=Mock();context=Mock();wrapped=Mock();context.wrap_socket.return_value=wrapped
        conn=d.PinnedHTTPS("cppreference.com",context=d.TLS,timeout=1)
        conn._context=context
        with patch.object(d,"resolve_public",return_value=[addr]) as resolve,patch.object(socket,"socket",return_value=sock):
            conn.connect()
            resolve.assert_called_once_with("cppreference.com")
            sock.connect.assert_called_once_with(("8.8.8.8",443))
            context.wrap_socket.assert_called_once_with(sock,server_hostname="cppreference.com")
            self.assertIs(conn.sock,wrapped)

    def test_block_redirect_before_connect(self):
        conn=Mock();res=Mock();res.status=302;res.getheader.side_effect=lambda k,*a: "https://127.0.0.1/" if k=="Location" else None
        with patch.object(d,"https_request",return_value=(conn,res)) as request:
            with self.assertRaises(d.Refused):d.fetch_doc("https://cppreference.com/w/cpp",d.settings({}))
            self.assertEqual(request.call_count,1)
            conn.close.assert_called_once()

    def test_body_and_tool_validation(self):
        for raw in (b'{"jsonrpc":"2.0","method":"ping","method":"tools/call"}',
                    b'[{"jsonrpc":"2.0","method":"ping"}]', b'{"jsonrpc":"2.0","method":"ping","id":NaN}'):
            with self.assertRaises(d.Refused):d.parse_rpc(raw)
        def msg(name,args):
            return {"jsonrpc":"2.0","method":"tools/call","id":1,"params":{"name":name,"arguments":args}}
        self.assertEqual(d.tool_query(msg("microsoft_docs_search",{"query":"HLSL ddx"}),True),"HLSL ddx")
        for pair in [("unapproved",{"query":"test"}),("microsoft_docs_search",{"query":"x"*501}),
                     ("microsoft_docs_search",{"query":"x","url":"https://bad.test"}),
                     ("microsoft_docs_fetch",{"url":"https://127.0.0.1/a"}),
                     ("microsoft_docs_fetch",{"url":"https://other.example/a"})]:
            with self.assertRaises(d.Refused):d.tool_query(msg(*pair),True)

    def test_bounded_read_and_html(self):
        response=Mock(); response.getheader.return_value=None;response.read1.side_effect=[b"1234",b"5"]
        with self.assertRaises(d.Refused):d.read_bounded(response,4,float("inf"))
        page=d.TextPage();page.feed("<html><script>hidden</script><nav>menu</nav><h1>Function</h1><pre>int f();\n  x;</pre></html>")
        self.assertIn("int f();\n  x;",page.text())
        self.assertNotIn("hidden",page.text());self.assertNotIn("menu",page.text())

class GatewayTests(unittest.TestCase):
    def start_gateway(self,kind,config=None):
        server=d.Gateway(("127.0.0.1",0),kind,config or {},client="127.0.0.1")
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        return server

    def request(self,server,method="POST",msg=None,headers=None,path="/mcp",raw=None):
        conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
        body=raw if raw is not None else (json.dumps(msg) if msg is not None else None)
        heads={"Content-Type":"application/json"} if body else {}
        heads.update(headers or {})
        try:
            conn.request(method,path,body,heads)
            response=conn.getresponse();return response.status,response.read(),dict(response.getheaders())
        finally:conn.close()

    def rpc(self,method,params=None):
        return {"jsonrpc":"2.0","id":1,"method":method,"params":params or {}}

    def test_web_mcp_no_arbitrary_destinations(self):
        s=self.start_gateway("web",{"rate":1})
        r=self.request(s,msg=self.rpc("initialize",{"protocolVersion":"2025-11-25"}))
        self.assertEqual(json.loads(r[1])["result"]["protocolVersion"],"2025-11-25")
        r=self.request(s,msg=self.rpc("tools/list"));self.assertEqual(json.loads(r[1])["result"]["tools"][0]["name"],"documentation_fetch")
        self.assertEqual(self.request(s,"GET")[0],405)
        with patch.object(d,"fetch_doc",return_value=("Test doc",42)) as fetch:
            def call(url):
                return self.request(s,msg=self.rpc("tools/call",{"name":"documentation_fetch","arguments":{"url":url}}))
            self.assertEqual(call("https://127.0.0.1/")[0],400)
            self.assertEqual(call("https://cppreference.com/w/cpp")[0],200)
            self.assertEqual(call("https://cppreference.com/w/cpp")[0],429)
            self.assertEqual(fetch.call_count,1)
        self.assertEqual(self.request(s,msg=self.rpc("ping"),headers={"Origin":"https://evil.test"})[0],403)
        self.assertEqual(self.request(s,msg=self.rpc("ping"),headers={"Host":"localhost"})[0],403)
        self.assertEqual(self.request(s,"CONNECT",path="cppreference.com:443")[0],403)
        self.assertEqual(self.request(s,raw=b"x"*8193)[0],413)

    def test_learn_uses_fixed_endpoint_and_only_safe_headers(self):
        s=self.start_gateway("learn")
        conn=Mock();res=Mock();res.status=200
        hdr={"Content-Type":"application/json","MCP-Session-Id":"session-a","Content-Length":"2"}
        res.getheader.side_effect=lambda key,default=None:hdr.get(key,default)
        res.read1.side_effect=[b"{}",b""]
        req=self.rpc("tools/call",{"name":"microsoft_docs_search","arguments":{"query":"HLSL ddx"}})
        with patch.object(d,"https_request",return_value=(conn,res)) as upstream:
            status,body,headers=self.request(s,msg=req,headers={"Authorization":"secret","Cookie":"sid=secret","MCP-Protocol-Version":"2025-11-25","MCP-Session-Id":"session-a"})
            self.assertEqual((status,body),(200,b"{}"))
            self.assertEqual(headers["MCP-Session-Id"],"session-a")
            host,path,method,outbound,headers=upstream.call_args.args
            self.assertEqual((host,path,method),("learn.microsoft.com","/api/mcp","POST"))
            self.assertEqual(json.loads(outbound),req)
            self.assertNotIn("Authorization",headers);self.assertNotIn("Cookie",headers)
            self.assertEqual(headers["Mcp-Name"],"microsoft_docs_search")
            self.assertEqual(self.request(s,msg=self.rpc("tools/call",{"name":"other","arguments":{}}))[0],403)
            self.assertEqual(upstream.call_count,1)

    def test_sse_stream_does_not_block_second_request(self):
        s=self.start_gateway("learn")
        started=threading.Event();release=threading.Event()
        class Stream:
            status=200
            def getheader(self,k,default=None):
                return {"Content-Type":"text/event-stream"}.get(k,default)
            def read1(self,n):
                if not started.is_set():
                    started.set()
                    if not release.wait(3):raise OSError("timeout")
                    return b"data: {}\n\n"
                return b""
            def close(self):pass
        def mocked(host,path,method,body,headers):
            if method=="GET":return Mock(),Stream()
            res=Mock();res.status=200
            res.getheader.side_effect=lambda k,default=None:{"Content-Type":"application/json","Content-Length":"2"}.get(k,default)
            res.read1.side_effect=[b"{}",b""]
            return Mock(),res
        result=[]
        with patch.object(d,"https_request",side_effect=mocked):
            t=threading.Thread(target=lambda:result.append(self.request(s,"GET")),daemon=True);t.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request(s,msg=self.rpc("tools/list"))[0],200)
            finally:release.set();t.join(4)
            self.assertEqual(result[0][:2],(200,b"data: {}\n\n"))

if __name__=="__main__":unittest.main()
