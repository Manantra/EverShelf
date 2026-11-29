#!/usr/bin/env python3
"""Issue #54: prevent phantom IN entries during empty-stock reconciliation."""
import json
import runpy
import sqlite3
import tempfile
import uuid
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
f = runpy.run_path(str(ROOT / "scripts/test-api-token-autogen.py"), run_name="qa")

with tempfile.TemporaryDirectory(prefix="qa54-ledger-") as tmp:
    q = f["sandbox"](Path(tmp)/"app", {"API_TOKEN":"qa-only","SHOPPING_MODE":"internal",
        "REPORT_ENABLED":"false","BARCODE_OFFLINE_ENABLED":"false","BACKUP_ENABLED":"false"})
    (q/"api/index.php").write_bytes((ROOT/"api/index.php").read_bytes())
    (q/"data/bring_catalog.json").write_text('{"de2it":{},"it2de":{}}')
    s = f["Server"](q)
    def post(action, payload):
        req = Request(s.url+action, data=json.dumps(payload).encode(),
            headers={"Content-Type":"application/json","X-API-Token":"qa-only","X-EverShelf-Request":"1"},method="POST")
        with urlopen(req,timeout=20) as r:
            result=json.load(r)
        assert result["success"],result
        return result
    def product(label, stock=None, unit="g"):
        p=post("product_save",{"name":"QA "+label,"name_user_set":1,"lang":"de","category":"cereali",
            "unit":unit,"default_quantity":500 if unit=="g" else 1,"package_unit":unit})
        pid=p["id"]
        if stock is not None:
            post("inventory_add",{"product_id":pid,"quantity":stock,"unit":unit,"location":"dispensa"})
        return pid
    def history(pid,typ,qty,undone=0):
        with sqlite3.connect(q/"data/evershelf.db") as db:
            db.execute("INSERT INTO transactions(product_id,type,quantity,location,notes,undone,created_at) VALUES (?,?,?,'dispensa','QA historical gap',?,datetime('now','-20 days'))",(pid,typ,qty,undone))
    def state(pid):
        with sqlite3.connect(q/"data/evershelf.db") as db:
            stock=db.execute("SELECT COALESCE(SUM(quantity),0) FROM inventory WHERE product_id=?",(pid,)).fetchone()[0]
            tx=db.execute("SELECT type,quantity,notes,undone FROM transactions WHERE product_id=? ORDER BY id",(pid,)).fetchall()
            assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"
        return stock,tx
    def reconcile(pid):
        return post("inventory_confirm_finished",{"product_id":pid,"add_to_shopping":False})
    try:
        pid=product("empty flour")
        history(pid,"out",200)
        before=state(pid)
        for _ in range(2):
            r=reconcile(pid)
            assert r["reconciled"]==0 and state(pid)==before,(r,state(pid),before)
        print("PASS empty shelf: negative ledger preserved, repeated reconciliation creates no IN",flush=True)
        pid=product("zero row")
        history(pid,"waste",100)
        with sqlite3.connect(q/"data/evershelf.db") as db:
            db.execute("INSERT INTO inventory(product_id,quantity,location) VALUES (?,0,'dispensa')",(pid,))
        before=state(pid)
        assert reconcile(pid)["reconciled"]==0 and state(pid)==before
        print("PASS zero row and historical waste do not invent purchase",flush=True)
        pid=product("trace flour",100)
        with sqlite3.connect(q/"data/evershelf.db") as db:
            db.execute("UPDATE inventory SET quantity=0.001 WHERE product_id=?",(pid,))
        history(pid,"out",200)
        before=state(pid)
        assert reconcile(pid)["reconciled"]==0 and state(pid)==before
        print("PASS trace stock below product threshold does not invent IN",flush=True)
        pid=product("real stock",500)
        history(pid,"out",200)
        before=state(pid)
        r=reconcile(pid);after=state(pid)
        assert r["reconciled"]==200 and after[0]==500 and after[1][:-1]==before[1] and after[1][-1][:2]==("in",200),(r,after)
        assert reconcile(pid)["reconciled"]==0 and state(pid)==after
        print("PASS genuine remaining stock: existing explicit ledger correction retained",flush=True)
        pid=product("positive gap")
        history(pid,"in",100)
        r=reconcile(pid)
        assert r["reconciled"]==100 and state(pid)[0]==0 and state(pid)[1][-1][:2]==("out",100)
        print("PASS positive historical credit still reconciled with OUT",flush=True)
        pid=product("undone history")
        history(pid,"out",200,1)
        before=state(pid)
        assert reconcile(pid)["reconciled"]==0 and state(pid)==before
        print("PASS undone history ignored",flush=True)
        for loc in ("dispensa","__all__"):
            pid=product("use "+loc,500)
            history(pid,"out",200)
            before=state(pid)
            payload={"product_id":pid,"use_all":True,"location":loc,"_offline_op_id":uuid.uuid4().hex}
            r=post("inventory_use",payload)
            after=state(pid)
            assert after[0]==0 and after[1][:-1]==before[1] and after[1][-1][:2]==("out",500),(r,after)
            replay=post("inventory_use",payload)
            assert replay.get("idempotent_replay") and state(pid)==after,replay
            print("PASS actual use-all and receipt replay:",loc,flush=True)
        pid=product("waste pack",500)
        history(pid,"out",200)
        before=state(pid)
        payload={"product_id":pid,"use_all":True,"location":"__all__","notes":"Buttato|spoiled","_offline_op_id":uuid.uuid4().hex}
        r=post("inventory_use",payload);after=state(pid)
        assert after[0]==0 and after[1][:-1]==before[1] and after[1][-1][:2]==("waste",500),(r,after)
        assert post("inventory_use",payload).get("idempotent_replay") and state(pid)==after
        print("PASS waste and replay preserve real transaction types",flush=True)
    finally:
        s.close()
