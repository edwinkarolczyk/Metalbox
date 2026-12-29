import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from metalbox_core import MetalboxStore, DEFAULT_ROUTE
from metalbox_server import serve, account, create_cert, backup, dispatch
from lan_client import RemoteStore


class PilotTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.store=MetalboxStore(self.root/"pilot.sqlite")
        self.order=self.store.create_order(code="ZL-900",client="Test",deadline="2027-01-05",
            priority="NORMALNY",status="NOWE",items=[dict(symbol="X",name="A",quantity=12)])
        self.item=self.order["items"][0]["id"]

    def test_buffer_concurrent(self):
        self.store.buffer_move("P","Przyjęcie",10)
        def reserve(_):
            try:
                self.store.buffer_move("P","Rezerwacja",7,"ZL-900")
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(reserve,range(2))),1)
        self.store.buffer_move("P","Zwolnienie",2,"ZL-900")
        self.store.buffer_move("P","Zużycie",5,"ZL-900")
        self.assertEqual(self.store.buffer_overview(),[dict(symbol="P",stock=5,free=5,reserved=0)])
        self.assertEqual(len(self.store.buffer_history()),4)
        with self.assertRaises(ValueError):
            self.store.buffer_move("P","Zużycie",1,"ZL-900")

    def test_delivery_final_operation_and_duplicate(self):
        args=("ZL-900",self.item,3,"wz1")
        with self.assertRaises(ValueError):
            self.store.deliver(*args)
        for dept in DEFAULT_ROUTE:
            self.store.add_department_good_qty("ZL-900",dept,8)
        self.store.deliver(*args)
        with self.assertRaises(ValueError):
            self.store.deliver(*args)
        with self.assertRaises(ValueError):
            self.store.deliver("ZL-900",self.item,6,"WZ2")
        self.assertEqual(self.store.shipping_overview()[0]["shipped"],3)
        self.assertEqual(len(self.store.delivery_history("ZL-900")),1)

    def test_piecework_approval_correction(self):
        self.store.ensure_development_employees_seeded()
        emp=self.store.list_employees(active_only=True)[0]["id"]
        self.store.add_department_good_qty("ZL-900","Laser",8)
        event=self.store.piecework_events()[0]["id"]
        self.store.assign_piecework(event,emp,5,45)
        with self.assertRaises(ValueError):
            self.store.assign_piecework(event,emp,4,45)
        self.store.void_piecework(self.store.piecework_history()[0]["id"])
        self.store.assign_piecework(event,emp,8,45)
        self.assertEqual(self.store.piecework_events()[0]["assigned"],8)
        self.assertEqual(len(self.store.piecework_history()),2)

    def test_backup(self):
        copy=MetalboxStore(backup(self.root/"pilot.sqlite"))
        self.assertEqual(copy.get_order("ZL-900"),self.order)
        copy.db_path.rename(self.root / "restored.sqlite")

    def test_worker_scope(self):
        worker=dict(name="Operator",role="PRACOWNIK",department="Laser")
        for op in ("assign_piecework","deliver","piecework_history","_connect","add_audit_event"):
            with self.assertRaises(ValueError):
                dispatch(self.store,worker,op,[],{})
        with self.assertRaises(ValueError):
            dispatch(self.store,worker,"add_department_good_qty",["ZL-900","Malarnia",3],{})
        dispatch(self.store,worker,"add_department_good_qty",["ZL-900","Laser",3],{"actor":"Admin"})
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT actor FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()[0],"Operator")

    def test_lan(self):
        try:
            import cryptography
        except ImportError:
            self.skipTest("Test serwera wymaga cryptography")
        host="127.0.0.1"
        create_cert(self.root,host)
        server=serve(self.root,host,0)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def client(name,role):
            return RemoteStore(host,account(self.root,name,role,"Laser"),self.root/"server.crt",server.server_port)
        manager=client("K","KIEROWNIK")
        worker=client("P","PRACOWNIK")
        worker.add_department_good_qty("ZL-900","Laser",3)
        self.assertEqual(manager.list_department_queue("Laser")[0]["good_qty"],3)
        with self.assertRaises(ValueError):
            worker.piecework_history()
        account(self.root,"P","PRACOWNIK","Laser")
        with self.assertRaises(ValueError):
            worker.list_orders()

    def test_pilot_screens(self):
        import app
        qt=app.QApplication.instance() or app.QApplication([])
        self.store.ensure_development_employees_seeded()
        with patch.object(app.QMessageBox,"question",return_value=app.QMessageBox.Yes):
            page=app.SemiProductsPage(lambda:None,self.store)
            page.refresh_data()
            page.symbol.setCurrentText("P")
            page.record()
            self.assertEqual(page.table.rowCount(),1)
            for dept in DEFAULT_ROUTE:
                self.store.add_department_good_qty("ZL-900",dept,8)
            pay=app.PieceworkPage(lambda:None,self.store)
            pay.refresh_data()
            pay.events.selectRow(0)
            pay.approve()
            self.assertEqual(pay.history.rowCount(),1)
            ship=app.ShippingPage(lambda:None,self.store)
            ship.refresh_data()
            ship.table.selectRow(0)
            ship.doc.setText("W1")
            ship.issue()
            self.assertEqual(ship.table.item(0,7).text(),"1")
        qt.processEvents()

    def test_issue(self):
        self.store.report_issue(self.item,"Laser","Brak materiału")
        alert=next(r for r in self.store.list_alerts() if r["kind"]=="problem")
        self.store.resolve_issue(alert["issue_id"])
        self.assertFalse(any(r["kind"]=="problem" for r in self.store.list_alerts()))

    def test_explicit_plan_link(self):
        self.store.create_product(symbol="M1",name="Test")
        snapshot=self.store.create_plan_snapshot(source_name="A",snapshot_path="A",sha256="A",
            size_bytes=1,sheet_name="PLAN",header_row=1,
            rows=[dict(row_key="x",row_no=2,order_code="1",name="Test",symbol="",quantity=1)])
        sid=snapshot["id"]
        self.store.link_plan_product(sid,"x","M1")
        self.assertEqual(self.store.get_plan_acceptance_preview(sid)["matched_count"],1)
        self.store.accept_plan_snapshot(sid)
        self.assertEqual(self.store.list_accepted_plan_items()[0]["symbol"],"M1")
        with self.assertRaises(ValueError):
            self.store.link_plan_product(sid,"x","")
