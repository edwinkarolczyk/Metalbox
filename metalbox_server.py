"""Serwer pilotażowy LAN. Uruchom python metalbox_server.py --help."""
import argparse
from contextlib import closing
import hashlib
import inspect
import ipaddress
import json
import os
import secrets
import sqlite3
import ssl
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from metalbox_core import MetalboxStore, SCHEMA_VERSION
from lan_client import PORT

READ = set("""
dashboard_alert_count dashboard_live_orders department_summary get_department_session
get_item_department_capacity get_latest_plan_snapshot get_order get_order_item_edit_states
get_order_stage_progress get_product get_rework_target_departments list_alerts list_department_queue
list_employees list_orders list_plan_snapshot_rows list_product_bom list_product_hints
list_product_operations list_products list_quality_events list_rework_jobs list_transport_movements
list_transport_units product_hint_stats quality_summary list_accepted_plan_items
""".split())
WORK = set("""
report_issue add_department_good_qty add_session_worker finish_production_session pause_production_session
remove_session_worker report_quality_quantity resume_production_session start_production_session
""".split())
MANAGE = set("""
accept_plan_snapshot accepted_department_plan_summary add_product_bom_item add_product_operation
create_employee create_order create_plan_snapshot create_product delete_product_bom_item
delete_product_operation get_accepted_plan_bom_summary get_plan_acceptance_preview
get_plan_publication_preview list_accepted_department_plan list_accepted_plan_operation_loads
list_accepted_plan_requirements list_audit_events list_worker_work_log move_product_operation
move_transport_unit production_report publish_accepted_department_plan rebuild_accepted_plan_operation_loads
rebuild_accepted_plan_requirements register_transport_unit set_transport_handover shipping_overview
transition_rework_job update_order update_product buffer_move buffer_history buffer_overview
delivery_items delivery_history deliver piecework_events piecework_history assign_piecework void_piecework
resolve_issue add_audit_event link_plan_product import_product_hints
""".split())


def dispatch(store, identity, method, args, kwargs):
    if method == "identity":
        return dict(identity, schema=SCHEMA_VERSION)
    manager = identity["role"] in ("KIEROWNIK","ADMIN")
    if method not in READ | WORK and not (manager and method in MANAGE):
        raise ValueError("Brak uprawnienia do operacji.")
    if method=="get_plan_acceptance_preview" and not manager:
        raise ValueError("Wymagany kierownik.")
    if method=="production_report":
        args[:2]=[datetime.fromisoformat(v) for v in args[:2]]
    fn = getattr(store,method)
    sig = inspect.signature(fn)
    if "actor" in sig.parameters:
        kwargs["actor"] = identity["name"]
    params = sig.bind(*args, **kwargs)
    if method in WORK and not manager and params.arguments.get("department") != identity["department"]:
        raise ValueError("Operacja spoza przypisanego działu.")
    if method=="add_audit_event" and kwargs.get("action")!="order_opened":
        raise ValueError("Niedozwolony wpis.")
    result = fn(*params.args,**params.kwargs)
    if method=="list_employees" and not manager:
        for employee in result:
            employee["email"]=""
    return result


def create_cert(root,host):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    if (root/"server.key").exists() or (root/"server.crt").exists():
        raise ValueError("Certyfikat już istnieje.")
    key = rsa.generate_private_key(public_exponent=65537,key_size=3072)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    try:
        san = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        san = x509.DNSName(host)
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([san]),critical=False)
        .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),critical=False)
        .sign(key,hashes.SHA256()))
    with os.fdopen(os.open(root/"server.key",os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),"wb") as stream:
        stream.write(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    (root/"server.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def account(root, name, role, department):
    name=name.strip()
    if not name or (role=="PRACOWNIK" and not department):
        raise ValueError("Wpisz nazwę i przypisz dział pracownikowi.")
    key=secrets.token_urlsafe(32)
    digest=hashlib.sha256(key.encode()).hexdigest()
    with closing(sqlite3.connect(root/"accounts.sqlite")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS accounts(name TEXT PRIMARY KEY, digest TEXT, role TEXT, department TEXT)")
        db.execute("INSERT OR REPLACE INTO accounts VALUES(?,?,?,?)",(name,digest,role,department))
    return key


def serve(root, host, port=PORT):
    store = MetalboxStore(root/"pilot.sqlite")
    lock = threading.Lock()
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root/"server.crt", root/"server.key")

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, **body):
            data=json.dumps(body,allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            try:
                if self.path!="/pilot":
                    return self.reply(404,error="Nieznana ścieżka.")
                digest=hashlib.sha256(self.headers.get("Authorization","").removeprefix("Bearer ").encode()).hexdigest()
                with closing(sqlite3.connect(root/"accounts.sqlite")) as db, db:
                    db.row_factory=sqlite3.Row
                    row=db.execute("SELECT name,role,department FROM accounts WHERE digest=?",(digest,)).fetchone()
                if not row:
                    return self.reply(403,error="Nieprawidłowy lub wycofany klucz konta.")
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=16000000:
                    return self.reply(413,error="Sprawdź wielkość danych.")
                method,args,kwargs=json.loads(self.rfile.read(size))
                with lock:
                    result=dispatch(store,dict(row),method,args,kwargs)
                self.reply(200,value=result)
            except ValueError as exc:
                self.reply(400,error=str(exc))
            except (TypeError,KeyError,AttributeError,IndexError,sqlite3.Error,OverflowError):
                self.reply(400,error="Sprawdź dane i stan bazy na serwerze.")

    class Server(ThreadingHTTPServer):
        def finish_request(self,request,address):
            request.settimeout(20)
            with context.wrap_socket(request,server_side=True) as conn:
                super().finish_request(conn,address)
    return Server((host,port), Handler)


def backup(path):
    if not path.is_file():
        raise ValueError("Baza nie istnieje.")
    dest = path.with_name(path.stem+datetime.now().strftime("-%Y%m%d-%H%M%S-%f.sqlite"))
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(dest)) as target:
        source.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise ValueError("Niepoprawna kopia.")
    return dest


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("command",choices=["init","user","run","backup","revoke"])
    parser.add_argument("--root",type=Path,default=Path.home()/"MetalboxServer")
    parser.add_argument("--host",default="127.0.0.1")
    parser.add_argument("--name",default="Kierownik")
    parser.add_argument("--role",choices=["KIEROWNIK","PRACOWNIK"],default="KIEROWNIK")
    parser.add_argument("--department",default="Laser")
    a=parser.parse_args()
    a.root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if a.command=="init":
        create_cert(a.root,a.host)
        MetalboxStore(a.root/"pilot.sqlite")
    if a.command in ("init","user"):
        print("Klucz konta (zapisz teraz):",account(a.root,a.name,a.role,a.department))
    elif a.command=="run":
        print(f"Metalbox HTTPS {a.host}:{PORT}")
        serve(a.root,a.host).serve_forever()
    elif a.command=="backup":
        print(backup(a.root/"pilot.sqlite"))
    elif a.command=="revoke":
        with closing(sqlite3.connect(a.root/"accounts.sqlite")) as db, db:
            db.execute("DELETE FROM accounts WHERE name=?",(a.name,))
