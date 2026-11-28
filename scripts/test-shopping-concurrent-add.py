#!/usr/bin/env python3
"""Real multi-process HTTP tests for atomic internal shopping batches (#49)."""
import concurrent.futures
import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import runpy
import sqlite3
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
fixture = runpy.run_path(str(ROOT / "scripts/test-api-token-autogen.py"), run_name="qa")
sandbox, Server, PHP = fixture["sandbox"], fixture["Server"], fixture["PHP"]
token = "qa-shopping-only"
received = []
catalog_calls = []
slow_entered = threading.Event()
slow_release = threading.Event()
slow_finished = threading.Event()
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        catalog_calls.append(self.path)
        data = b'{}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_POST(self):
        assert self.path == "/api/webhook/qa-only"
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        received.append(data)
        if data["specification"] == "qa-slow":
            slow_entered.set()
            slow_release.wait(4)
            slow_finished.set()
        self.send_response(204)
        self.end_headers()
    def log_message(self, *args):
        pass

def post(server, action, payload):
    req = Request(server.url+action, data=json.dumps(payload).encode(),
                  headers={"Content-Type":"application/json","X-API-Token":token,"X-EverShelf-Request":"1"},
                  method="POST")
    try:
        with urlopen(req, timeout=25) as r:
            return r.status, json.load(r)
    except HTTPError as e:
        return e.code, json.load(e)

def add(server, name, spec="1"):
    return post(server, "shopping_add", {"items":[{"name":name,"specification":spec}]})

def success(pair):
    status, result = pair
    assert status == 200 and result["success"], pair
    return result

def race(servers, calls):
    barrier = threading.Barrier(len(calls))
    def invoke(i):
        barrier.wait(timeout=5)
        return success(calls[i](servers[i]))
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(invoke, range(len(calls))))

def check(ok, message):
    assert ok, message
    print("PASS", message, flush=True)

def rows(q):
    with sqlite3.connect(q/"data/evershelf.db") as db:
        return db.execute("SELECT name, specification FROM shopping_list ORDER BY id").fetchall()

def worker(q):
    subprocess.run([PHP,str(q/"api/cron_ha_webhooks.php")], cwd=q, check=True, capture_output=True, timeout=25)

def events(q, async_mode, before):
    if async_mode:
        assert len(received) == before, "network before worker"
        worker(q)
    return received[before:]

def scenario(base, async_mode, receiver):
    received.clear()
    catalog_calls.clear()
    url = f"http://127.0.0.1:{receiver.server_port}"
    q = sandbox(base, {"API_TOKEN":token,"SHOPPING_MODE":"internal","HA_ENABLED":"true",
                        "HA_WEBHOOK_ASYNC":str(async_mode).lower(),"HA_URL":url,
                        "HA_WEBHOOK_ID":"qa-only","HA_WEBHOOK_EVENTS":"shopping_add","REPORT_ENABLED":"false"})
    # Use current worktree and redirect the public catalog only in the fixture.
    src=(ROOT/"api/index.php").read_text()
    (q/"api/index.php").write_text(src.replace("https://web.getbring.com/locale/articles.it-IT.json",url+"/catalog"))
    servers=[Server(q) for _ in range(4)]
    try:
        assert servers[0].get("get_settings",token)[0] == 200
        # A cold catalog plus a non-empty blocklist must not force network I/O.
        with sqlite3.connect(q/"data/evershelf.db") as db:
            db.execute("INSERT INTO app_settings(key,value) VALUES('bring_blocklist',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (json.dumps({"reis": {"ts":int(time.time()),"until_finished":True}}),))
        if async_mode: worker(q)
        for name in ("Reis", "Bohnen", "Linsen", "Paprika", "Tomaten", "Kartoffeln"):
            before=len(received)
            count=len(rows(q))
            result=race(servers,[lambda s,n=name: add(s,n) for _ in servers])
            check(sum(x["added"] for x in result)==1 and sum(x["skipped"] for x in result)==3,
                  f"{async_mode}: {name} four requests => one add, three skips")
            assert len(rows(q))==count+1
            assert len(events(q,async_mode,before))==1
        check(not catalog_calls,"local shopping with cold catalog makes no catalog HTTP requests")
        # Generic aliases, case-insensitive variants, and conflicting quantities.
        before=len(received);count=len(rows(q))
        result=race(servers,[lambda s,n=n: add(s,n) for n in ["Latte","LATTE","Latte intero","Latte fresco"]])
        check(sum(x["added"] for x in result)==1 and sum(x["skipped"] for x in result)==3 and len(rows(q))==count+1,
              f"{async_mode}: generic and case variants collapse to one row")
        assert len(events(q,async_mode,before))==1
        before=len(received);count=len(rows(q))
        result=race(servers,[lambda s,i=i: add(s,"Nudeln",str(i)) for i in range(1,5)])
        check(sum(x["added"] for x in result)==1 and sum(x["updated"] for x in result)==3 and len(rows(q))==count+1,
              f"{async_mode}: different specs serialize as one add and three updates")
        assert rows(q)[-1][1] in {"1","2","3","4"}
        assert len(events(q,async_mode,before))==1
        # Template and normal add contend on the same shared core.
        template=success(post(servers[0],"templates_save",{"name":"QA","items":[{"name":"Gurken","quantity":1,"unit":"pz"}]}))
        tid=template["id"]
        before=len(received);count=len(rows(q))
        result=race(servers[:2],[lambda s:post(s,"templates_apply",{"id":tid,"target":"shopping"}),
                                 lambda s:add(s,"Gurken","1 pz")])
        check(sum(x["added"] for x in result)==1 and len(rows(q))==count+1,
              f"{async_mode}: template + regular add share atomic core")
        assert len(events(q,async_mode,before))==1
        before=len(received);count=len(rows(q))
        recipe={"recipe":{"title":"QA","ingredients":[{"name":"Broccoli","qty":"500 g"}]},"lang":"de"}
        result=race(servers[:2],[lambda s:post(s,"recipe_shopping_add",recipe),
                                 lambda s:add(s,"Broccoli")])
        check(result[0]["summary"]["added"]+result[1]["added"]==1 and len(rows(q))==count+1,
              f"{async_mode}: recipe + regular add share atomic core")
        assert len(events(q,async_mode,before))==1
        before=len(received);count=len(rows(q))
        result=success(post(servers[0],"shopping_add",{"items":[{"name":"Äpfel"},{"name":"ÄPFEL"},{"name":"Birnen"}]}))
        check(result["added"]==2 and result["skipped"]==1 and len(rows(q))==count+2,
              f"{async_mode}: multi-item batch and in-batch duplicate")
        assert len(events(q,async_mode,before))==2
        # Abort the second insert after the first was attempted. No partial DB write,
        # no changed blocklist, no emitted events.
        before=len(received);snapshot=rows(q)
        with sqlite3.connect(q/"data/evershelf.db") as db:
            blocked=json.dumps({"karotten":{"ts":int(time.time()),"until_finished":True}})
            db.execute("INSERT INTO app_settings(key,value) VALUES('bring_blocklist',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(blocked,))
            db.execute("CREATE TRIGGER qa_abort_second BEFORE INSERT ON shopping_list WHEN lower(new.name)='bananen' BEGIN SELECT RAISE(ABORT,'qa failure'); END")
        status,result=post(servers[0],"shopping_add",{"items":[{"name":"Karotten"},{"name":"Bananen"}]})
        check(status==500 and not result["success"] and result["error"]=="shopping_add_failed" and rows(q)==snapshot,
              f"{async_mode}: second insert failure rolls back entire batch")
        assert not events(q,async_mode,before)
        with sqlite3.connect(q/"data/evershelf.db") as db:
            assert db.execute("SELECT value FROM app_settings WHERE key='bring_blocklist'").fetchone()[0]==blocked
            db.execute("DROP TRIGGER qa_abort_second")
        # Direct slow webhook must not keep the pantry DB write-locked.
        if not async_mode:
            before=len(received)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                first=pool.submit(add,servers[0],"Haferflocken","qa-slow")
                try:
                    assert slow_entered.wait(5)
                    second=pool.submit(add,servers[1],"Zwiebeln")
                    check(second.result(timeout=2)[1]["added"]==1 and not slow_finished.is_set(),
                          "unrelated API commits while direct webhook is waiting")
                finally:
                    slow_release.set()
                success(first.result(timeout=6))
            assert len(received)==before+2
        with sqlite3.connect(q/"data/evershelf.db") as db:
            check(db.execute("PRAGMA quick_check").fetchone()[0]=="ok","pantry integrity")
        if async_mode:
            worker(q)
            with sqlite3.connect(q/"data/ha_webhook_outbox/events.db") as db:
                assert db.execute("SELECT count(*) FROM events").fetchone()[0]==0
    except Exception:
        for log in (q/"logs").glob("*.log"):
            print("fixture diagnostics", "\n".join(log.read_text(errors="replace").splitlines()[-20:]), flush=True)
        raise
    finally:
        for s in servers:s.close()

receiver=ThreadingHTTPServer(("127.0.0.1",0),Handler)
threading.Thread(target=receiver.serve_forever,daemon=True).start()
try:
    with tempfile.TemporaryDirectory(prefix="qa-shopping-atomic-") as temp:
        p=Path(temp)
        scenario(p/"direct",False,receiver)
        scenario(p/"queued",True,receiver)
finally:
    slow_release.set()
    receiver.shutdown()
    receiver.server_close()
