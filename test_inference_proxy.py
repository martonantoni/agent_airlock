import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
import inference_proxy as q
from console_ui import ProxyProcess

class ProxyTests(unittest.TestCase):
    def test_sse_metrics_chunk_boundaries(self):
        m=q.ResponseMetrics(True,time.monotonic()-2)
        with patch.object(q,"emit") as emit:
            for chunk in [b'data: {"choices":[{"delta":{"reasoning_con',
                          b'tent":"private text"}}]}\r',b'\n\r\n',
                          b'data: {"usage":{"prompt_tokens":50,"completion_tokens":9}}\n',
                          b'data: [DONE]\n\n']:
                m.feed(chunk)
            result=m.finish()
            self.assertTrue(m.done)
            self.assertEqual(result["completion_tokens"],9)
            self.assertIn("first_token",result)
            self.assertNotIn("private text",str(result))
            self.assertEqual(emit.call_args.args[0],"first_token")
    def test_bounded_buffer_and_non_streaming(self):
        m=q.ResponseMetrics(False,time.monotonic())
        m.feed(b'x'*(m.LIMIT+1))
        self.assertTrue(m.overflow)
        self.assertEqual(len(m.buffer),0)
        m=q.ResponseMetrics(False,time.monotonic())
        m.feed(b'{"choices":[{"message":{"content":"private"}}],"usage":{"completion_tokens":12}}')
        self.assertEqual(m.finish()["completion_tokens"],12)
        self.assertIsNone(m.first)
    def test_gateway_preserves_fixed_restrictions_and_stream(self):
        stream=(b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                b'data: {"usage":{"completion_tokens":1}}\n\n'
                b'data: [DONE]\n\n')
        calls=[]
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def do_POST(self):
                calls.append((self.path,json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Type","text/event-stream")
                self.end_headers();self.wfile.write(stream)
        upstream=HTTPServer(("127.0.0.1",0),Upstream)
        thread=threading.Thread(target=upstream.serve_forever,daemon=True);thread.start()
        self.addCleanup(upstream.server_close);self.addCleanup(upstream.shutdown)
        events=[]
        with patch.multiple(q,CLIENT="127.0.0.1",UPSTREAM_PORT=upstream.server_port,MANAGED=True),patch.object(q,"emit",side_effect=lambda event,**fields:events.append((event,fields))):
            gateway=q.Gateway(("127.0.0.1",0),q.Handler)
            thread=threading.Thread(target=gateway.serve_forever,daemon=True);thread.start()
            try:
                def post(path,body):
                    conn=http.client.HTTPConnection("127.0.0.1",gateway.server_port,timeout=3)
                    try:
                        conn.request("POST",path,body=json.dumps(body),headers={"Content-Type":"application/json"})
                        resp=conn.getresponse();return resp.status,resp.read()
                    finally:conn.close()
                body={"model":q.MODEL,"messages":[{"role":"user","content":"private prompt"}],"stream":True}
                self.assertEqual(post("/api/pull",body)[0],403)
                self.assertEqual(post("/v1/chat/completions",{**body,"model":"unapproved"})[0],403)
                self.assertEqual(post("/v1/chat/completions",body),(200,stream))
                self.assertEqual(len(calls),1)
                self.assertEqual(calls[0],("/v1/chat/completions",body))
                self.assertNotIn("private prompt",str(events))
                self.assertIn("request_finished",[e[0] for e in events])
                self.assertTrue(events[-1][1]["ok"])
            finally:
                gateway.shutdown();gateway.server_close()
    def test_managed_child_exits_on_parent_pipe_close(self):
        code='import sys,inference_proxy as p; p.BIND="127.0.0.1"; p.PORT=0; sys.argv.append("--managed"); p.main()'
        p=subprocess.Popen([sys.executable,"-u","-c",code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            self.assertEqual(json.loads(p.stdout.readline())["event"],"ready")
            p.stdin.close()
            self.assertEqual(p.wait(timeout=3),0)
        finally:
            if p.poll() is None:p.kill();p.wait()
            for f in (p.stdin,p.stdout,p.stderr):
                if not f.closed:f.close()

if __name__=="__main__":unittest.main()
