#!/usr/bin/env python3
"""Compare direct and queued HA event delivery using disposable API/cron fixtures.
Bring transport is redirected only in the temporary source copy; no live credentials.
"""
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.parse import parse_qs
import datetime as dt
import json, runpy, tempfile, threading, sqlite3, subprocess, shutil, uuid, concurrent.futures

ROOT=Path(__file__).resolve().parent.parent
fixture=runpy.run_path(str(ROOT/"scripts/test-api-token-autogen.py"),run_name="qa")
sandbox,Server,PHP=fixture["sandbox"],fixture["Server"],fixture["PHP"]
received=[]
bring=[]
purchases={}
get_mode="normal"
write_mode={}
redirect_hits=[]
class Handler(BaseHTTPRequestHandler):
    def reply(self,body,status=200):
        b=json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(b)))
        self.end_headers();self.wfile.write(b)
    def do_GET(self):
        if self.path=="/must-not-follow": redirect_hits.append(self.path)
        if self.path.startswith("/rest/v2/bringlists/"):
            if get_mode=="503": self.reply({"error":"unavailable"},503);return
            if get_mode=="invalid": self.reply({"unexpected":[]});return
            if get_mode=="malformed":
                self.send_response(200);self.send_header("Content-Length","1");self.end_headers();self.wfile.write(b"{");return
            self.reply({"purchase":[{"name":k,"specification":v} for k,v in purchases.items()]})
        else:self.reply({},404)
    def do_PUT(self):
        if self.path=="/must-not-follow": redirect_hits.append(self.path)
        data=parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(),keep_blank_values=True)
        name=data.get("purchase",[""])[0];spec=data.get("specification",[""])[0]
        bring.append((name,spec))
        mode=write_mode.get(name.lower())
        if mode in ("disconnect","commit-disconnect"):
            if mode=="commit-disconnect": purchases[name]=spec
            self.close_connection=True
            return
        if mode=="redirect":
            self.send_response(302)
            self.send_header("Location","/must-not-follow")
            self.send_header("Content-Length","0")
            self.end_headers();return
        if mode=="204":
            purchases[name]=spec
            self.send_response(204);self.end_headers();return
        if isinstance(mode,int):
            self.reply({"error":"synthetic rejected write"},mode);return
        if name.lower()=="paprika":
            self.reply({"error":"synthetic rejected update"},503);return
        purchases[name]=spec;self.reply({})
    def do_POST(self):
        assert self.path=="/api/webhook/qa-only"
        received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.reply({})
    def log_message(self,*args):pass
r=ThreadingHTTPServer(("127.0.0.1",0),Handler)
threading.Thread(target=r.serve_forever,daemon=True).start()
url=f"http://127.0.0.1:{r.server_port}"

def post(s,action,data,*,success=True):
    req=Request(s.url+action,data=json.dumps(data).encode(),headers={"Content-Type":"application/json","X-API-Token":"qa-only-token","X-EverShelf-Request":"1"},method="POST")
    with urlopen(req,timeout=15) as response:result=json.load(response)
    assert result.get("success") is success,(action,result)
    return result
def cli(q,name):
    result=subprocess.run([PHP,str(q/"api"/name)],cwd=q,capture_output=True,text=True,timeout=30)
    assert result.returncode==0,(name,result.stdout,result.stderr)
    return result.stdout
def normalize(rows):
    return [{k:v for k,v in x.items() if k!="ts"} for x in rows]
def drain(q,async_mode,before):
    if async_mode:
        assert len(received)==before,"network delivery before worker"
        cli(q,"cron_ha_webhooks.php")
        with sqlite3.connect(q/"data/ha_webhook_outbox/events.db") as db:
            assert db.execute("SELECT count(*) FROM events").fetchone()[0]==0
    return normalize(received[before:])

def deplete(q,s,async_mode):
    product=post(s,"product_save",{"name":"Gurken","name_user_set":1,"lang":"de",
        "category":"verdura","unit":"conf","default_quantity":1,"package_unit":"conf"})
    pid=product["id"]
    post(s,"inventory_add",{"product_id":pid,"quantity":2,"unit":"conf","location":"dispensa"})
    before=len(received)
    payload={"product_id":pid,"use_all":True,"location":"__all__","_offline_op_id":str(uuid.uuid4())}
    result=post(s,"inventory_use",payload)
    assert result.get("added_to_shopping"),result
    replay=post(s,"inventory_use",payload)
    assert replay.get("idempotent_replay"),replay
    events=drain(q,async_mode,before)
    assert len(events)==1 and events[0]["event"]=="shopping_add",events
    assert "gurke" in events[0]["item"].lower(),events
    with sqlite3.connect(q/"data/evershelf.db") as db:
        assert db.execute("SELECT COALESCE(SUM(quantity),0) FROM inventory WHERE product_id=?",(pid,)).fetchone()[0]==0
    print("PASS",async_mode,"depletion and replay emit a single shopping event",flush=True)
    return events

def bring_failure_matrix(q,s,async_mode):
    global get_mode
    # Each failed write must report the original name, not emit a webhook,
    # and preserve previously confirmed state.
    for status in (400,401,403,429,500,503,"disconnect","redirect"):
        name="Tomaten"
        write_mode[name.lower()]=status
        before=len(received);calls=len(bring)
        result=post(s,"shopping_add",{"items":[{"name":name,"specification":"1"}]},success=False)
        assert result["added"]==0 and result["errors"]==[name],(status,result)
        assert len(bring)==calls+1 and name not in purchases,(status,bring)
        assert drain(q,async_mode,before)==[],status
        print("PASS",async_mode,"unconfirmed PUT",status,flush=True)
    assert not redirect_hits,redirect_hits
    # Lost acknowledgement after a remote commit is not proof of rejection.
    write_mode["tomaten"]="commit-disconnect"
    before=len(received);calls=len(bring)
    result=post(s,"shopping_add",{"items":[{"name":"Tomaten","specification":"1"}]},success=False)
    assert purchases["Tomaten"]=="1" and result["added"]==0 and result["errors"]==["Tomaten"],result
    assert len(bring)==calls+1 and drain(q,async_mode,before)==[]
    write_mode.clear()
    # A deliberate subsequent user request re-reads the list and skips it.
    result=post(s,"shopping_add",{"items":[{"name":"Tomaten","specification":"1"}]})
    assert result["skipped"]==1 and len(bring)==calls+1 and drain(q,async_mode,before)==[]
    print("PASS",async_mode,"lost acknowledgement after commit stays unconfirmed, no automatic retry",flush=True)
    write_mode["linsen"]=503
    before=len(received)
    result=post(s,"shopping_add",{"items":[{"name":"Linsen","specification":"9","update_spec":True}]},success=False)
    assert result["updated"]==0 and result["errors"]==["Linsen"] and purchases["Linsen"]=="2",result
    assert drain(q,async_mode,before)==[]
    write_mode.clear()
    for mode in ("503","invalid","malformed"):
        get_mode=mode
        calls=len(bring);before=len(received)
        result=post(s,"shopping_add",{"items":[{"name":"Karotten","specification":"1"}]},success=False)
        assert result["added"]==0 and result["errors"]==["Karotten"] and len(bring)==calls,result
        assert drain(q,async_mode,before)==[]
        print("PASS",async_mode,"unverified GET stops mutation",mode,flush=True)
    get_mode="normal"
    write_mode["karotten"]="204"
    before=len(received)
    result=post(s,"shopping_add",{"items":[{"name":"Karotten","specification":"1"},
        {"name":"Karotten","specification":"1"}]})
    assert result["added"]==1 and result["skipped"]==1 and result["errors"]==[],result
    assert [e["item"] for e in drain(q,async_mode,before)]==["Karotten"]
    write_mode.clear()
    before=len(received)
    result=post(s,"shopping_add",{"items":[{"name":"Linsen","specification":"3","update_spec":True}]})
    assert result["added"]==0 and result["updated"]==1 and purchases["Linsen"]=="3",result
    assert drain(q,async_mode,before)==[]
    print("PASS",async_mode,"204 empty-body success, duplicate input, update-only no Add webhook",flush=True)

def scenario(p,async_mode,bring_mode=False):
    q=sandbox(p,{"HA_ENABLED":"true","HA_WEBHOOK_ASYNC":str(async_mode).lower(),"HA_URL":url,
        "HA_WEBHOOK_ID":"qa-only","HA_WEBHOOK_EVENTS":"expiry,weekly_digest,shopping_add,shopping_remove,shopping_trip_complete,stock_update",
        "API_TOKEN":"qa-only-token","SHOPPING_MODE":"bring" if bring_mode else "internal",
        "BRING_EMAIL":"qa@example.invalid" if bring_mode else "",
        "BRING_PASSWORD":"qa-only" if bring_mode else "",
        "BACKUP_ENABLED":"false","BARCODE_OFFLINE_ENABLED":"false","REPORT_ENABLED":"false",
        "NOTIFY_HEALTHCHECK_URL":"","LOG_LEVEL":"DEBUG"})
    shutil.copy2(ROOT/"api/index.php",q/"api/index.php")
    # Seed the catalog to avoid any catalog lookup; redirect all Bring REST calls.
    (q/"data/bring_catalog.json").write_text('{"de2it":{},"it2de":{}}')
    if bring_mode:
        index=q/"api/index.php";src=index.read_text()
        assert "https://api.getbring.com" in src
        index.write_text(src.replace("https://api.getbring.com",url))
        (q/"data/bring_token.json").write_text(json.dumps({"access_token":"qa-only","uuid":"qa-user","bringListUUID":"qa-list","expires":4102444800}))
    received.clear();bring.clear();purchases.clear()
    s=Server(q)
    try:
        if bring_mode:
            purchases.update({"Reis":"1","Linsen":"1"})
            result=post(s,"shopping_add",{"items":[{"name":"Reis","specification":"1"},{"name":"Linsen","specification":"2","update_spec":True},{"name":"Bohnen","specification":"3"},{"name":"Paprika","specification":"4"}]},success=False)
            events=drain(q,async_mode,0)
            assert purchases=={"Reis":"1","Linsen":"2","Bohnen":"3"},purchases
            assert any(e["event"]=="shopping_add" and e["item"]=="Bohnen" for e in events),events
            assert (result["added"],result["updated"],result["skipped"],result["errors"])==(1,1,1,["Paprika"]),result
            assert [e["item"] for e in events]==["Bohnen"],events
            print("Bring",async_mode,"response",result,"remote list",purchases,"events",events,flush=True)
            depleted=deplete(q,s,async_mode)
            assert any("gurke" in key.lower() for key in purchases),purchases
            baseline={"result":result,"purchases":dict(purchases),"events":events+depleted,"calls":list(bring)}
            bring_failure_matrix(q,s,async_mode)
            return baseline
        # Real HTTP routes plus actual CLI scripts.
        a=post(s,"shopping_add",{"items":[{"name":"Reis","specification":"1"},{"name":"Linsen","specification":"2"}]})
        assert a["added"]==2
        a=post(s,"shopping_remove",{"name":"Reis","purchased":True})
        assert a["removed"]==1
        a=post(s,"shopping_trip_complete",{})
        assert a["cleared"]==1
        events=drain(q,async_mode,0)
        assert [x["event"] for x in events]==["shopping_add","shopping_add","shopping_remove","shopping_trip_complete"],events
        assert events[2]["removed"]==1 and events[2]["purchased"] is True
        assert events[3]["cleared"]==1 and "Linsen" in events[3]["names"]
        print("PASS",async_mode,"shopping add/remove/trip payloads",flush=True)
        # Seed dates through the API, then invoke real cron.
        p1=post(s,"product_save",{"name":"QA Joghurt","name_user_set":1,"lang":"de","category":"latticini","unit":"conf","default_quantity":1,"package_unit":"conf"})
        p2=post(s,"product_save",{"name":"QA Frischmilch","name_user_set":1,"lang":"de","category":"latticini","unit":"conf","default_quantity":1,"package_unit":"conf"})
        for product,offset in [(p1,1),(p2,-2)]:
            post(s,"inventory_add",{"product_id":product["id"],"quantity":1,"unit":"conf","location":"frigo","expiry_date":str(dt.datetime.now(dt.timezone.utc).date()+dt.timedelta(days=offset))})
        before=len(received)
        output=cli(q,"cron_smart_shopping.php")
        cron_events=drain(q,async_mode,before)
        assert [x["event"] for x in cron_events]==["expiry_alert","expiry_alert"],(cron_events,output)
        assert {x["type"] for x in cron_events}=={"expiring_soon","expired"},cron_events
        assert all(x["count"]==1 and len(x["items"])==1 for x in cron_events)
        before=len(received)
        cli(q,"cron_smart_shopping.php")
        assert drain(q,async_mode,before)==[],"daily expiry notification repeated"
        before=len(received)
        cli(q,"cron_weekly_digest.php")
        digest=drain(q,async_mode,before)
        assert len(digest)==1 and digest[0]["event"]=="weekly_digest" and digest[0]["expiring_7d"]==1 and digest[0]["expired"]==1,digest
        print("PASS",async_mode,"expiry alias, daily guard, weekly digest",flush=True)
        # Conflict resolution and replay must send one event after one committed write.
        with sqlite3.connect(q/"data/evershelf.db") as db:
            iid,rev=db.execute("SELECT id,revision FROM inventory WHERE product_id=?",(p1["id"],)).fetchone()
        before=len(received)
        payload={"id":iid,"product_id":p1["id"],"revision":rev,"mode":"replace",
                 "quantity":2,"_offline_op_id":str(uuid.uuid4())}
        result=post(s,"inventory_conflict_resolve",payload)
        assert result["quantity"]==2,result
        replay=post(s,"inventory_conflict_resolve",payload)
        assert replay["idempotent_replay"],replay
        resolution=drain(q,async_mode,before)
        assert len(resolution)==1 and resolution[0]["event"]=="stock_update" and resolution[0]["quantity"]==2,resolution
        print("PASS",async_mode,"offline conflict resolution/replay emits one event",flush=True)
        depleted=deplete(q,s,async_mode)
        # Disabled event filter must be respected in both modes, including queued rows.
        before=len(received)
        cli(q,"cron_weekly_digest.php") if async_mode else None
        env=q/".env";env.write_text(env.read_text().replace("expiry,weekly_digest,shopping_add,shopping_remove,shopping_trip_complete,stock_update","shopping_add"))
        cli(q,"cron_weekly_digest.php")
        assert drain(q,async_mode,before)==[],"filtered event delivered"
        with sqlite3.connect(q/"data/evershelf.db") as db:
            assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"
        print("PASS",async_mode,"event filter and database integrity",flush=True)
        return events,cron_events,digest,resolution,depleted
    finally:s.close()
def parallel_distinct(p):
    q=sandbox(p,{"HA_ENABLED":"true","HA_WEBHOOK_ASYNC":"true","HA_URL":url,
        "HA_WEBHOOK_ID":"qa-only","HA_WEBHOOK_EVENTS":"shopping_add",
        "API_TOKEN":"qa-only-token","SHOPPING_MODE":"internal","REPORT_ENABLED":"false"})
    (q/"data/bring_catalog.json").write_text('{"de2it":{},"it2de":{}}')
    received.clear()
    servers=[Server(q) for _ in range(4)]
    try:
        cli(q,"cron_ha_webhooks.php") # initialise the idle worker
        names=["Reis","Linsen","Bohnen","Paprika","Haferflocken","Nudeln",
               "Tomaten","Kartoffeln","Karotten","Gurken","Äpfel","Bananen"]
        for offset in range(0,len(names),4):
            barrier=threading.Barrier(4)
            def add(i):
                barrier.wait(timeout=5)
                return post(servers[i],"shopping_add",{"items":[{"name":names[offset+i],"specification":"1"}]})
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results=list(pool.map(add,range(4)))
            assert all(x["added"]==1 for x in results),results
        with sqlite3.connect(q/"data/evershelf.db") as db:
            actual=[row[0] for row in db.execute("SELECT name FROM shopping_list")]
            assert len(actual)==len(names),actual
            assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"
        events=drain(q,True,0)
        assert sorted(e["item"] for e in events)==sorted(actual),events
        cli(q,"cron_ha_webhooks.php")
        assert len(received)==len(names)
        print("PASS 12 distinct concurrent writes via four independent HTTP servers, 12 matching deliveries",flush=True)
    finally:
        for server in servers:server.close()

try:
    with tempfile.TemporaryDirectory(prefix="evershelf-ha-event-matrix-") as temp:
        p=Path(temp)
        direct=scenario(p/"direct",False)
        queued=scenario(p/"queued",True)
        assert direct==queued,(direct,queued)
        print("PASS direct/queued API and cron payload parity",flush=True)
        b1=scenario(p/"bring-direct",False,True)
        b2=scenario(p/"bring-queued",True,True)
        assert b1==b2,(b1,b2)
        print("PASS direct/queued Bring transport parity and correct acknowledgement",flush=True)
        parallel_distinct(p/"parallel")
finally:r.shutdown();r.server_close()
