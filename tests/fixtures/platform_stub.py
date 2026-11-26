"""Deterministic Docker integration fixture. No real model or target traffic."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def reply(self,data,status=200):
        raw=json.dumps(data).encode();self.send_response(status)
        self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def do_GET(self):
        path=urlsplit(self.path).path
        if path.startswith('/api/v1/challenges/'):
            return self.reply({'id':path.rsplit('/',1)[-1],'name':'Offline smoke','category':'misc','questions':[{'id':'flag','prompt':'Submit FLAG{fixture}'}]})
        if path.endswith('/status'):return self.reply({'status':'ready','attack_surface':{'services':[]}})
        self.reply({'items':[]})
    def do_DELETE(self):self.reply({'deleted':True})
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
        if self.path=='/api/v1/instances':return self.reply({'id':'smoke-instance'})
        if self.path=='/api/v1/submissions':return self.reply({'correct':body.get('answer')=='FLAG{fixture}'})
        if self.path=='/v1/chat/completions':
            content=json.dumps({'tool':'submit_flag','question_id':'flag','flag':'FLAG{fixture}'})
            return self.reply({'choices':[{'message':{'content':content}}]})
        self.reply({'error':'no path'},404)


if __name__=='__main__':ThreadingHTTPServer(('0.0.0.0',8080),Handler).serve_forever()
