"""Render Web Service. Receives paid events, stores and verifies them asynchronously.
The root endpoint is a public health check. No client or contract data is public.
"""
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row
import ontera_infinitepay as ip

settings=ip.Settings(lambda k:os.environ.get(k,""))

def db():
    return psycopg.connect(os.environ["DATABASE_URL"],row_factory=dict_row,
                           sslmode="require",connect_timeout=15,prepare_threshold=None)

def worker():
    while True:
        try:
            if ip.process_one(db,settings):
                continue
        except Exception as exc:
            # No body, secret, database URL or personal info in logs.
            print("Falha temporaria no processamento:",type(exc).__name__,flush=True)
            time.sleep(15)
        time.sleep(3)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        # Callback URL contains secret; never log raw HTTP requests.
        pass

    def answer(self,status,payload):
        data=json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        try: self.wfile.write(data)
        except (BrokenPipeError,ConnectionResetError): pass

    def do_GET(self):
        path=urlsplit(self.path).path
        if path=="/":
            self.answer(200,{"service":"ontera-infinitepay","status":"online"})
        elif path=="/ready":
            if not settings.ready or not hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+settings.secret):
                self.answer(403,{"ready":False}); return
            try:
                with db() as conn:
                    marker=conn.execute("SELECT marker FROM ontera_ip_installation WHERE singleton").fetchone()
                    conn.execute("SELECT 1 FROM ontera_ip_events LIMIT 1").fetchone()
                    conn.execute("SELECT 1 FROM ontera_ip_charges LIMIT 1").fetchone()
                self.answer(200,{"ready":bool(marker),"marker":marker["marker"],"handle":settings.handle,"creditor_tax":settings.tax})
            except Exception:
                self.answer(503,{"ready":False})
        else:
            self.answer(404,{"error":"not_found"})

    def do_POST(self):
        if not settings.ready or not hmac.compare_digest(urlsplit(self.path).path,"/webhook/"+settings.secret):
            self.answer(404,{"error":"not_found"}); return
        try:
            length=int(self.headers.get("Content-Length","0"))
            if not 0<length<=65536:
                self.answer(400,{"error":"invalid_body"}); return
            self.connection.settimeout(12)
            body=json.loads(self.rfile.read(length))
            accepted=ip.enqueue_event(db,body)
            if not accepted:
                self.answer(400,{"error":"unknown_order"}); return
        except (ValueError,ip.IntegrationError,OSError):
            self.answer(400,{"error":"invalid_event"}); return
        except Exception as exc:
            print("Falha temporaria ao gravar evento:",type(exc).__name__,flush=True)
            self.answer(503,{"error":"retry"}); return
        # ACK only after the event is committed to PostgreSQL.
        self.answer(200,{"accepted":True})

if __name__=="__main__":
    if not settings.ready or not os.environ.get("DATABASE_URL"):
        raise SystemExit("Configure DATABASE_URL e as variaveis INFINITEPAY do receptor.")
    threading.Thread(target=worker,daemon=True).start()
    server=ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","10000"))),Handler)
    print("Receptor ONTERA iniciado.",flush=True)
    server.serve_forever()
