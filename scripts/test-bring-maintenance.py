#!/usr/bin/env python3
"""Isolated HTTP/CLI Bring maintenance failures, no real accounts or external requests."""
import json, runpy, sqlite3, subprocess, tempfile, threading, shutil, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.parse import parse_qs
ROOT=Path(__file__).resolve().parent.parent
f=runpy.run_path(str(ROOT/"scripts/test-api-token-autogen.py"),run_name="qa")
sandbox,Server,PHP=f["sandbox"],f["Server"],f["PHP"]
items={}; calls=[]; faults={}; get_fault=[False]
class Handler(BaseHTTPRequestHandler):
    def reply(self, status=200, obj=None):
        b=json.dumps(obj).encode() if obj is not None else b""
        self.send_response(status);self.send_header("Content-Length",str(len(b)));self.end_headers()
        if b:self.wfile.write(b)
    def do_GET(self):
        assert self.path=="/rest/v2/bringlists/qa-list",self.path
        if get_fault[0]:self.reply(503,{});return
        self.reply(200,{"purchase":[{"name":n,"specification":v} for n,v in items.items()],"recently":[]})
    def do_PUT(self):
        assert self.path=="/rest/v2/bringlists/qa-list",self.path
        data=parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(),keep_blank_values=True)
        op="remove" if "remove" in data else "purchase"
        n=data[op][0];spec=data.get("specification",[""])[0]
        calls.append((op,n,spec))
        mode=faults.get((op,n),204)
        if mode not in (204,"commit-disconnect","noop","source-edit","readback-fail"):
            self.reply(mode,{});return
        if mode!="noop":
            if op=="remove":items.pop(n,None)
            else:items[n]=spec
        if mode=="source-edit":items["Latte fresco"]="3 L"
        if mode=="readback-fail":get_fault[0]=True
        if mode=="commit-disconnect":self.close_connection=True;return
        self.reply(204)
    def log_message(self,*args):pass

def reset(data,fail=None):
    items.clear();items.update(data);calls.clear();faults.clear();faults.update(fail or {});get_fault[0]=False
def post(s,action,data=None):
    req=Request(s.url+action,data=json.dumps(data or {}).encode(),headers={"Content-Type":"application/json","X-API-Token":"qa-only-token","X-EverShelf-Request":"1"},method="POST")
    with urlopen(req,timeout=30) as r:return json.load(r)
def check(ok,msg):
    assert ok,(msg,dict(items),list(calls))
    print("PASS",msg,flush=True)
def local_state(q):
    with sqlite3.connect(q/"data/evershelf.db") as db:
        return db.execute("SELECT key,value FROM app_settings WHERE key LIKE '%dismiss%' OR key='bring_blocklist' ORDER BY key").fetchall()
def cli(q,source):
    p=subprocess.run([PHP,"-r","define('CRON_MODE',true); require 'api/index.php'; $db=getDB(); "+source],cwd=q,capture_output=True,text=True,timeout=40)
    assert p.returncode==0,(p.stdout,p.stderr)
    return json.loads(p.stdout)
r=ThreadingHTTPServer(("127.0.0.1",0),Handler)
threading.Thread(target=r.serve_forever,daemon=True).start()
try:
    with tempfile.TemporaryDirectory(prefix="qa50-maintenance-") as temp:
        q=sandbox(Path(temp)/"app",{"API_TOKEN":"qa-only-token","SHOPPING_MODE":"bring","BRING_EMAIL":"qa@example.invalid","BRING_PASSWORD":"qa-only","REPORT_ENABLED":"false","BACKUP_ENABLED":"false","BARCODE_OFFLINE_ENABLED":"false","LOG_LEVEL":"DEBUG"})
        url=f"http://127.0.0.1:{r.server_port}"
        (q/"api/index.php").write_text((ROOT/"api/index.php").read_text().replace("https://api.getbring.com",url))
        shutil.copy2(ROOT/"api/cron_smart_shopping.php",q/"api/cron_smart_shopping.php")
        (q/"data/bring_catalog.json").write_text('{"de2it":{},"it2de":{}}')
        (q/"data/bring_token.json").write_text(json.dumps({"access_token":"qa-only","uuid":"qa-user","bringListUUID":"qa-list","expires":4102444800}))
        s=Server(q)
        try:
            assert s.get("get_settings","qa-only-token")[0]==200
            p=post(s,"product_save",{"name":"Latte fresco","name_user_set":1,"lang":"it","category":"latticini","unit":"conf","default_quantity":1,"package_unit":"conf"})
            assert p["success"],p
            with sqlite3.connect(q/"data/evershelf.db") as db:db.execute("UPDATE products SET shopping_name='Latte' WHERE id=?",(p["id"],))
            before=local_state(q)
            reset({"Reis":"1"},{("remove","Reis"):503})
            a=post(s,"shopping_remove",{"name":"Reis","rawName":"Reis","purchased":True,"seasonal_dismiss":True})
            check(not a["success"] and not a["removed"] and items=={"Reis":"1"} and local_state(q)==before,"failed remove leaves remote and local state unchanged")
            check(len(calls)==1,"failed remove not retried under alternative key")
            reset({"Reis":"1"});get_fault[0]=True
            a=post(s,"shopping_remove",{"name":"Reis","purchased":True})
            check(not a["success"] and not calls and local_state(q)==before,"failed list read prevents remove and local state changes")
            reset({"Reis":"1"},{("remove","Reis"):"noop"})
            a=post(s,"shopping_remove",{"name":"Reis","purchased":True})
            check(not a["success"] and items=={"Reis":"1"} and local_state(q)==before,"2xx without actual removal is unconfirmed")
            reset({"Reis":"1"},{("remove","Reis"):"commit-disconnect"})
            a=post(s,"shopping_remove",{"name":"Reis","purchased":True})
            check(not a["success"] and not items and local_state(q)==before,"lost removal acknowledgement does not set local block")
            reset({"Reis":"1","Reis vollkorn":"2"})
            a=post(s,"shopping_remove",{"name":"Reis","rawName":"missing-specific","purchased":True})
            check(not a["success"] and not calls and local_state(q)==before,"missing explicit raw key never removes a different article")
            reset({"Reis":"1"})
            a=post(s,"shopping_remove",{"name":"Reis","purchased":False})
            check(a["success"] and a["removed"] and not items and local_state(q)!=before,"confirmed remove sets local block")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):503})
            a=post(s,"bring_migrate_names")
            check(not a["success"] and a["migrated"]==0 and a["errors"]==1 and items=={"Latte fresco":"2 L"} and calls==[("purchase","Latte","2 L")],"migration add failure preserves source")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):"commit-disconnect"})
            a=post(s,"bring_migrate_names")
            check(not a["success"] and items=={"Latte fresco":"2 L","Latte":"2 L"} and len(calls)==1,"lost replacement acknowledgement leaves both rows")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):"noop"})
            a=post(s,"bring_migrate_names")
            check(not a["success"] and items=={"Latte fresco":"2 L"} and len(calls)==1,"2xx without replacement readback never removes source")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):"source-edit"})
            a=post(s,"bring_migrate_names")
            check(not a["success"] and items=={"Latte fresco":"3 L","Latte":"2 L"} and len(calls)==1,"source edited before readback: original preserved")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):"readback-fail"})
            a=post(s,"bring_migrate_names")
            check(not a["success"] and items=={"Latte fresco":"2 L","Latte":"2 L"} and len(calls)==1,"failed verification keeps original and replacement")
            check(time.time()-json.loads((q/"data/bring_migrate_ts.json").read_text())["ts"]<60,"manual failure refreshes background migration throttle")
            reset({"Latte fresco":"2 L"},{("remove","Latte fresco"):503})
            a=post(s,"bring_migrate_names")
            check(not a["success"] and items=={"Latte fresco":"2 L","Latte":"2 L"} and [c[0] for c in calls]==["purchase","remove"],"failed source remove leaves verified replacement")
            faults.clear();calls.clear()
            a=post(s,"bring_migrate_names")
            check(a["success"] and a["migrated"]==1 and items=={"Latte":"2 L"} and calls==[("remove","Latte fresco","")],"manual retry completes without rewriting replacement")
            reset({"Latte fresco":"2 L","Latte":"1 L"})
            a=post(s,"bring_migrate_names")
            check(a["success"] and a["migrated"]==1 and items=={"Latte":"1 L · 2 L"} and [c[0] for c in calls]==["purchase","remove"],"existing replacement merges specification before source removal")
            reset({"Latte fresco":"2 L","Latte":"1 L"},{("purchase","Latte"):503})
            a=cli(q,"echo json_encode(bringDedupeGenerics($db));")
            check(a["errors"]==1 and a["removed"]==0 and items=={"Latte fresco":"2 L","Latte":"1 L"} and len(calls)==1,"dedupe merge failure preserves both rows")
            faults.clear();calls.clear()
            a=cli(q,"echo json_encode(bringDedupeGenerics($db));")
            check(a["removed"]==1 and a["merged"]==1 and items=={"Latte":"1 L · 2 L"} and [c[0] for c in calls]==["purchase","remove"],"dedupe confirms merge before removing duplicate")
            reset({"Reis":"1","Bohnen":"2"},{("purchase","Bohnen"):503})
            a=post(s,"bring_clean_specs")
            check(not a["success"] and a["cleaned"]==1 and a["errors"]==1 and items=={"Reis":"","Bohnen":"2"},"clean specs reports partial failure")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):503})
            a=cli(q,"bringSyncFull($db,false);")
            check(not a["success"] and a["failed_stage"]=="migrate" and items=={"Latte fresco":"2 L"} and len(calls)==1,"full sync stops after migration failure")
            reset({"Latte fresco":"2 L"},{("purchase","Latte"):503})
            a=post(s,"bring_sync")
            check(not a["success"] and a["failed_stage"]=="migrate" and items=={"Latte fresco":"2 L"} and len(calls)==1,"HTTP full sync stops after migration failure")
            reset({"Latte fresco":"2 L","Latte":"1 L"},{("purchase","Latte"):503})
            # No explicit migration in this generic group; test separate dedupe stage.
            with sqlite3.connect(q/"data/evershelf.db") as db:db.execute("UPDATE products SET shopping_name=NULL WHERE id=?",(p["id"],))
            a=cli(q,"bringSyncFull($db,false);")
            check(not a["success"] and a["failed_stage"]=="dedupe" and items=={"Latte fresco":"2 L","Latte":"1 L"} and len(calls)==1,"full sync stops after dedupe failure")
            with sqlite3.connect(q/"data/evershelf.db") as db:db.execute("UPDATE products SET shopping_name='Latte' WHERE id=?",(p["id"],))

            reset({})
            cache=q/"data/smart_shopping_cache.json"
            cache.unlink(missing_ok=True)
            cache.write_text(json.dumps({"success":True,"items":[]}))
            a=cli(q,"bringSyncFull($db,false);")
            check(a["success"] and "dedupe_final" in a and not calls,"successful full sync reaches all stages")
            cache.unlink(missing_ok=True)
            reset({},{("purchase","Latte"):503})
            pid=int(p["id"])
            cli(q,f"bringQuickSyncProduct($db,{pid}); echo json_encode(['ok'=>true]);")
            check(not items and len(calls)==1,"quick sync failure does not create row")
            logs="\n".join(log.read_text(errors="replace") for log in (q/"logs").glob("*.log"))
            check("bringQuickSync: unconfirmed purchase" in logs and "bringQuickSync: added to Bring!" not in logs,"quick sync logs failure, not success")
            reset({})
            cli(q,f"bringQuickSyncProduct($db,{pid}); echo json_encode(['ok'=>true]);")
            check("Latte" in items,"quick sync success creates row")
            # Smart item errors propagate up to the full sync aggregate.
            reset({},{("purchase","Tomaten"):503})
            cache.write_text(json.dumps({"success":True,"items":[{"name":"Tomaten","shopping_name":"Tomaten","urgency":"critical","current_qty":0,"suggested_qty":2,"suggested_unit":"pz","edible_days":7}]}))
            a=cli(q,"bringSyncFull($db,false);")
            check(not a["success"] and a["failed_stage"]=="auto_add" and a["auto_add"]["errors"]==1 and not items,"full sync reports failed smart add and stops")
            faults.clear();calls.clear()
            a=cli(q,"bringSyncFull($db,false);")
            check(a["success"] and a["auto_add"]["added"]==1 and "Tomaten" in items,"smart add success counted")
            # Real cron must stop Bring! maintenance on failed GET; other duties continue.
            reset({});get_fault[0]=True
            proc=subprocess.run([PHP,str(q/"api/cron_smart_shopping.php")],cwd=q,capture_output=True,text=True,timeout=40)
            check(proc.returncode==0 and "bring_fetch_failed" in proc.stdout and "Bring! specs" not in proc.stdout and not calls,"cron logs failed Bring stage and stops later stages")
            with sqlite3.connect(q/"data/evershelf.db") as db:check(db.execute("PRAGMA quick_check").fetchone()[0]=="ok","SQLite integrity")
        finally:s.close()
finally:r.shutdown();r.server_close()
