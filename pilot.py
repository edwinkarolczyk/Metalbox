"""Rejestry pilotażowe. Każdy ruch i jego audyt zapisują się razem."""
from datetime import datetime, timezone
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS floor_issues(
 id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES order_items(id),
 department TEXT NOT NULL, message TEXT NOT NULL, actor TEXT NOT NULL, stamp TEXT NOT NULL,
 resolved_by TEXT, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS plan_links(
 snapshot_id INTEGER NOT NULL REFERENCES plan_snapshots(id) ON DELETE CASCADE,
 row_key TEXT NOT NULL, product_id INTEGER REFERENCES products(id),
 PRIMARY KEY(snapshot_id,row_key));
CREATE TABLE IF NOT EXISTS buffer_events(
 id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, order_id INTEGER REFERENCES orders(id),
 movement TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0),
 stock_delta INTEGER NOT NULL, reserved_delta INTEGER NOT NULL,
 actor TEXT NOT NULL, stamp TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS buffer_symbol ON buffer_events(symbol,order_id);
CREATE TABLE IF NOT EXISTS deliveries(
 id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES order_items(id),
 qty INTEGER NOT NULL, document TEXT NOT NULL COLLATE NOCASE,
 actor TEXT NOT NULL, stamp TEXT NOT NULL, UNIQUE(item_id,document));
CREATE TABLE IF NOT EXISTS piecework(
 id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES audit_events(id),
 employee_id INTEGER NOT NULL REFERENCES employees(id),
 qty INTEGER NOT NULL CHECK(qty>0), cents INTEGER NOT NULL CHECK(cents>=0),
 actor TEXT NOT NULL, stamp TEXT NOT NULL, void_by TEXT, void_at TEXT);
CREATE INDEX IF NOT EXISTS piecework_event ON piecework(event_id);
"""

def now():
    return datetime.now(timezone.utc).isoformat()


def amount(qty):
    if type(qty) is not int or not 1 <= qty <= 10000000:
        raise ValueError("Wpisz dodatnią liczbę całkowitą do 10 mln sztuk.")
    return qty


class Pilot:
    def report_issue(self, item_id, department, message, *, actor="TEST"):
        if not message.strip() or len(message)>500:
            raise ValueError("Wpisz opis problemu do 500 znaków.")
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM operation_progress WHERE order_item_id=? AND department=?",
                              (item_id,department)).fetchone():
                raise ValueError("Nie znaleziono operacji.")
            event=db.execute("INSERT INTO floor_issues VALUES(NULL,?,?,?,?,?,NULL,NULL)",
                             (item_id,department,message.strip(),actor,now()))
            self._audit_in_connection(db,actor=actor,action="issue_open",entity_type="issue",
                                      entity_id=str(event.lastrowid),payload=dict(item_id=item_id))

    def resolve_issue(self, issue_id, *, actor="TEST"):
        with self._connect() as db:
            if not db.execute("UPDATE floor_issues SET resolved_by=?,resolved_at=? WHERE id=? AND resolved_at IS NULL",
                              (actor,now(),issue_id)).rowcount:
                raise ValueError("Zgłoszenie jest już zamknięte.")
            self._audit_in_connection(db,actor=actor,action="issue_closed",entity_type="issue",
                                      entity_id=str(issue_id),payload={})

    def link_plan_product(self, snapshot_id, row_key, symbol, *, actor="TEST"):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT r.name FROM plan_snapshot_rows r JOIN plan_snapshots s
                ON s.id=r.snapshot_id WHERE s.id=? AND s.status='PODGLĄD' AND r.row_key=?
                AND TRIM(COALESCE(r.symbol,''))=''""",(snapshot_id,row_key)).fetchone()
            if row is None:
                raise ValueError("Wybierz pozycję bez symbolu z niezaakceptowanego podglądu.")
            if symbol:
                product = db.execute("SELECT id FROM products WHERE symbol=?",(symbol,)).fetchone()
                if not product:
                    raise ValueError("Brak produktu w katalogu.")
                db.execute("INSERT OR REPLACE INTO plan_links VALUES(?,?,?)",(snapshot_id,row_key,product[0]))
            else:
                db.execute("DELETE FROM plan_links WHERE snapshot_id=? AND row_key=?",(snapshot_id,row_key))
            self._audit_in_connection(db,actor=actor,action="plan_product_link",entity_type="plan",
                                      entity_id=str(snapshot_id),payload=dict(row=row_key,symbol=symbol))

    @staticmethod
    def _apply_links(db, snapshot_id, rows):
        links = dict(db.execute("""SELECT l.row_key,p.symbol FROM plan_links l
            JOIN products p ON p.id=l.product_id WHERE l.snapshot_id=?""",(snapshot_id,)))
        for row in rows:
            if row["row_key"] in links:
                row["symbol"] = links[row["row_key"]]
                row["linked"] = True

    def buffer_overview(self):
        with self._connect() as db:
            return [dict(r) for r in db.execute("""
                SELECT symbol, SUM(stock_delta) stock, SUM(reserved_delta) reserved,
                    SUM(stock_delta-reserved_delta) free
                FROM buffer_events GROUP BY symbol ORDER BY symbol""")]

    def buffer_history(self, symbol=""):
        with self._connect() as db:
            return [dict(r) for r in db.execute("""
                SELECT b.*, o.code FROM buffer_events b LEFT JOIN orders o ON b.order_id=o.id
                WHERE ?='' OR b.symbol=? ORDER BY b.id DESC""", (symbol, symbol))]

    def buffer_move(self, symbol, movement, qty, code="", *, actor="TEST"):
        symbol = symbol.strip().upper()
        amount(qty)
        changes = {"Przyjęcie": (qty, 0), "Rezerwacja": (0, qty),
                   "Zwolnienie": (0, -qty), "Zużycie": (-qty, -qty)}
        if not symbol or len(symbol)>100 or movement not in changes:
            raise ValueError("Sprawdź symbol półproduktu i rodzaj ruchu.")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            oid = None
            if movement != "Przyjęcie":
                order = db.execute("SELECT id,status FROM orders WHERE code=?", (code.strip().upper(),)).fetchone()
                if not order:
                    raise ValueError("Wybierz istniejące zlecenie.")
                if movement == "Rezerwacja" and order["status"] in ("ANULOWANE","ZAKOŃCZONE"):
                    raise ValueError("Wybierz otwarte zlecenie.")
                oid = order["id"]
            free, held = db.execute("""
                SELECT COALESCE(SUM(stock_delta-reserved_delta),0),
                COALESCE(SUM(CASE WHEN order_id=? THEN reserved_delta ELSE 0 END),0)
                FROM buffer_events WHERE symbol=?""", (oid, symbol)).fetchone()
            ds, dr = changes[movement]
            if free + ds - dr < 0 or held + dr < 0:
                raise ValueError(f"Wolne: {free} szt. Rezerwacja tego ZL: {held} szt.")
            db.execute("INSERT INTO buffer_events VALUES(NULL,?,?,?,?,?,?,?,?)",
                       (symbol, oid, movement, qty, ds, dr, actor, now()))
            self._audit_in_connection(db, actor=actor, action="buffer_move", entity_type="buffer",
                entity_id=symbol, payload=dict(order_id=oid, movement=movement, qty=qty))

    @staticmethod
    def _delivery_items(db, code):
        return [dict(r) for r in db.execute("""
            SELECT i.id, i.symbol, i.name, i.quantity, i.position_no,
              COALESCE((SELECT good_qty FROM operation_progress WHERE order_item_id=i.id
                        ORDER BY sequence_no DESC LIMIT 1),0) ready,
              COALESCE((SELECT SUM(qty) FROM deliveries WHERE item_id=i.id),0) shipped,
              o.status, EXISTS(SELECT 1 FROM operation_progress
                  WHERE order_item_id=i.id AND status='WSTRZYMANE') paused,
              EXISTS(SELECT 1 FROM rework_jobs WHERE order_item_id=i.id AND status IN
                  ('DO_NAPRAWY','W_NAPRAWIE','DO_KONTROLI')) repair
            FROM order_items i JOIN orders o ON o.id=i.order_id
            WHERE o.code=? AND i.source_kind IN ('','PRODUKT') ORDER BY i.position_no""",(code,))]

    def delivery_items(self, code):
        with self._connect() as db:
            return self._delivery_items(db, code)

    def delivery_history(self, code):
        with self._connect() as db:
            return [dict(r) for r in db.execute("""
                SELECT d.*,i.symbol,i.position_no FROM deliveries d JOIN order_items i ON i.id=d.item_id
                JOIN orders o ON o.id=i.order_id WHERE o.code=? ORDER BY d.id DESC""",(code,))]

    def deliver(self, code, item_id, qty, document, *, actor="TEST"):
        amount(qty)
        document = document.strip().upper()
        if not document or len(document)>100:
            raise ValueError("Wpisz numer dokumentu wydania.")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            r = next((r for r in self._delivery_items(db,code) if r["id"]==item_id),None)
            if not r or r["paused"] or r["repair"] or r["status"] in ("ANULOWANE","WSTRZYMANE"):
                raise ValueError("Sprawdź pozycję, wstrzymania i otwarte naprawy.")
            available = min(r["quantity"],r["ready"]) - r["shipped"]
            if qty > available:
                raise ValueError(f"Do wydania pozostało {available} szt.")
            try:
                db.execute("INSERT INTO deliveries VALUES(NULL,?,?,?,?,?)",
                           (item_id,qty,document,actor,now()))
            except sqlite3.IntegrityError as exc:
                raise ValueError("Ten dokument już zawiera wybraną pozycję.") from exc
            self._audit_in_connection(db, actor=actor, action="delivery", entity_type="order",
                entity_id=code, payload=dict(item_id=item_id, document=document, qty=qty))

    def piecework_events(self):
        with self._connect() as db:
            return [dict(r) for r in db.execute("""
                SELECT a.id,a.entity_id code,a.occurred_at stamp,
                 json_extract(a.payload_json,'$.department') department,
                 json_extract(a.payload_json,'$.quantity') qty,
                 COALESCE(SUM(p.qty),0) assigned
                FROM audit_events a LEFT JOIN piecework p ON p.event_id=a.id AND p.void_at IS NULL
                WHERE a.action='good_quantity_added' AND a.entity_type='order'
                GROUP BY a.id ORDER BY a.id DESC""")]

    def piecework_history(self):
        with self._connect() as db:
            return [dict(r) for r in db.execute("""
                SELECT p.*, e.name, a.entity_id code,a.occurred_at work_date,
                       json_extract(a.payload_json,'$.department') department
                FROM piecework p JOIN employees e ON e.id=p.employee_id
                JOIN audit_events a ON a.id=p.event_id ORDER BY p.id DESC""")]

    def assign_piecework(self, event_id, employee_id, qty, cents, *, actor="TEST"):
        amount(qty)
        if type(cents) is not int or not 0 <= cents <= 10000000:
            raise ValueError("Sprawdź stawkę w groszach.")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            available = db.execute("""
                SELECT json_extract(payload_json,'$.quantity') -
                 (SELECT COALESCE(SUM(qty),0) FROM piecework WHERE event_id=a.id AND void_at IS NULL)
                FROM audit_events a WHERE a.id=? AND action='good_quantity_added' AND entity_type='order'
                """,(event_id,)).fetchone()
            if not available or qty > available[0]:
                raise ValueError("Brak wystarczającej liczby nierozliczonych sztuk.")
            if not db.execute("SELECT 1 FROM employees WHERE id=? AND status='AKTYWNY'",(employee_id,)).fetchone():
                raise ValueError("Wskaż aktywnego pracownika.")
            cur=db.execute("INSERT INTO piecework(event_id,employee_id,qty,cents,actor,stamp) VALUES(?,?,?,?,?,?)",
                           (event_id,employee_id,qty,cents,actor,now()))
            self._audit_in_connection(db,actor=actor,action="piecework_approved",entity_type="piecework",
                                      entity_id=str(cur.lastrowid),payload=dict(event_id=event_id,qty=qty))

    def void_piecework(self, entry_id, *, actor="TEST"):
        with self._connect() as db:
            if not db.execute("UPDATE piecework SET void_by=?,void_at=? WHERE id=? AND void_at IS NULL",
                              (actor,now(),entry_id)).rowcount:
                raise ValueError("Nie ma takiego aktywnego rozliczenia.")
            self._audit_in_connection(db,actor=actor,action="piecework_void",entity_type="piecework",
                                      entity_id=str(entry_id),payload={})
