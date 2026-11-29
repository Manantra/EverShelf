#!/usr/bin/env python3
"""PHP/JS parity and real HTTP pack-consumption regression for #55."""
import json, runpy, sqlite3, subprocess, tempfile, uuid
from pathlib import Path
from urllib.request import Request, urlopen
ROOT = Path(__file__).resolve().parent.parent
f = runpy.run_path(str(ROOT/"scripts/test-api-token-autogen.py"), run_name="qa")
cases = [
    ("200 ml", 1.5, 1000, "ml", 1.5, 200, "ml", 1500, 1300),
    ("0,2 l", .2, 1, "l", 1.5, 200, "ml", 1500, 1300),
    ("2 dl", 2, 1, "l", 1.5, 200, "ml", 1500, 1300),
    ("20 cl", 20, 1000, "ml", 1.5, 200, "ml", 1500, 1300),
    ("500 g", .2, 1, "kg", .2, 500, "g", 200, 0),
    ("0.5 kg", .5, 500, "g", 2, 500, "g", 1000, 500),
    ("1 conf", 1, 250, "g", 3, 250, "g", 750, 500),
    ("0,5 Packung", .5, 250, "g", 2, 125, "g", 500, 375),
    ("980 ml", 980, 1000, "ml", 1, 980, "ml", 1000, 20),
    ("200 g", 200, 1000, "ml", 2, None, None, None, None),
    ("200 ml", 200, 0, "", 2, None, None, None, None),
    ("2 conf", 2, 0, "", 3, 2, "conf", 3, 1),
    ("2 conf", 2, 6, "pz", 3, 2, "conf", 3, 1),
    ("q.b.", 1, 1000, "ml", 2, None, None, None, None),
    ("200", 200, 1000, "ml", 2, None, None, None, None),
    ("1/2 l", .5, 1000, "ml", 2, None, None, None, None),
    ("0 ml", 1, 1000, "ml", 2, None, None, None, None),
]
fixtures = []
for label,raw,size,punit,stock,need,unit,have,remain in cases:
    ing = {"name":"QA product","qty":label,"qty_number":raw,"inventory_unit":"conf",
           "from_pantry":True,"product_id":1,"default_quantity":size,"package_unit":punit,
           "inventory_qty":stock,"stock_have":999,"stock_remain":999,"use_all_suggested":True}
    fixtures.append({"ing":ing,"stock":stock,"expected":[need,unit,have,remain]})
fixtures.append({"ing":dict(fixtures[0]["ing"],qty="0,2",qty_number=99,unit="l"),"stock":1.5,"expected":[200,"ml",1500,1300]})
fixtures.append({"ing":dict(fixtures[0]["ing"],qty="",qty_number=200,unit="ml"),"stock":1.5,"expected":[200,"ml",1500,1300]})
with tempfile.TemporaryDirectory(prefix="qa55-pack-") as tmp:
    q=f["sandbox"](Path(tmp)/"app",{"API_TOKEN":"qa-only","SHOPPING_MODE":"internal","REPORT_ENABLED":"false",
        "BARCODE_OFFLINE_ENABLED":"false","BACKUP_ENABLED":"false"})
    for name in ("api/index.php","api/lib/recipe_shopping.php"):
        (q/name).write_bytes((ROOT/name).read_bytes())
    (q/"data/bring_catalog.json").write_text('{"de2it":{},"it2de":{}}')
    php=f["PHP"]
    src="""define('CRON_MODE',true);require 'api/index.php';
    $cases=json_decode(stream_get_contents(STDIN),true);$out=[];
    foreach($cases as $c){$ing=$c['ing'];$row=$ing+['unit'=>'conf','quantity'=>$c['stock']];
        $row['unit']='conf';recipeApplyPantryQtyFields($ing,$row);
        $initial=$ing;recipeFinalizeIngQty($ing,$c['stock']);$out[]=['initial'=>$initial,'final'=>$ing];}
    echo json_encode($out);"""
    proc=subprocess.run([php,"-r",src],cwd=q,input=json.dumps(fixtures),capture_output=True,text=True,check=True)
    php_out=json.loads(proc.stdout)
    proc=subprocess.run(["node",str(ROOT/"scripts/test-recipe-pack-qty.js"),"--matrix"],
        input=json.dumps(fixtures),capture_output=True,text=True,check=True)
    js_out=json.loads(proc.stdout)
    for c,p,j in zip(fixtures,php_out,js_out,strict=True):
        need,unit,have,remain=c["expected"]
        for stage in (p["initial"],p["final"],j):
            if need is None:
                assert stage["recipe_qty_unverified"] and stage["qty"]==c["ing"]["qty"],(c,stage)
                assert "stock_have" not in stage and "use_all_suggested" not in stage,(c,stage)
            else:
                assert not stage.get("recipe_qty_unverified") and abs(stage["qty_number"]-need)<1e-6,(c,stage)
                assert stage["qty"]==f"{need:g} {unit}",(c,stage)
        if need is not None:
            for stage in (p["final"],j):
                assert (stage["stock_have"],stage["stock_remain"],stage["stock_unit"])==(have,remain,unit),(c,stage)
                assert not stage.get("use_all_suggested"),(c,stage)
        print("PASS PHP/JS",c["ing"]["qty"],c["ing"]["package_unit"],c["expected"],flush=True)
    s=f["Server"](q)
    def post(action,payload):
        req=Request(s.url+action,data=json.dumps(payload).encode(),headers={"Content-Type":"application/json",
            "X-API-Token":"qa-only","X-EverShelf-Request":"1"},method="POST")
        with urlopen(req,timeout=20) as r: result=json.load(r)
        assert result["success"],result
        return result
    try:
        pid=post("product_save",{"name":"QA Haferdrink","name_user_set":1,"lang":"de","category":"latticini",
            "unit":"conf","default_quantity":1000,"package_unit":"ml"})["id"]
        post("inventory_add",{"product_id":pid,"quantity":1.5,"unit":"conf","location":"dispensa"})
        # Actual client submitRecipeUse() provides this payload; stable intent is added by the API wrapper.
        proc=subprocess.run(["node",str(ROOT/"scripts/test-recipe-pack-qty.js"),"--payload"],
            input=json.dumps({"product_id":pid}),capture_output=True,text=True,check=True)
        payload=json.loads(proc.stdout)
        assert abs(payload["quantity"]-.2)<1e-9,payload
        payload["_offline_op_id"]=uuid.uuid4().hex
        post("inventory_use",payload)
        def state():
            with sqlite3.connect(q/"data/evershelf.db") as db:
                return (db.execute("SELECT SUM(quantity) FROM inventory WHERE product_id=?",(pid,)).fetchone()[0],
                        db.execute("SELECT type,quantity FROM transactions WHERE product_id=? ORDER BY id",(pid,)).fetchall())
        a=state()
        assert abs(a[0]-1.3)<1e-6 and a[1][-1][0]=="out" and abs(a[1][-1][1]-.2)<1e-6,a
        replay=post("inventory_use",payload)
        assert replay.get("idempotent_replay") and state()==a,(replay,state())
        print("PASS real client payload: 200 ml -> 0.2 packs -> 1300 ml remain; exactly one OUT on replay",flush=True)
        # Actual recipe shopping endpoint uses the original requirement, not stock.
        plan=post("recipe_shopping_add",{"recipe":{"title":"QA","ingredients":[{"name":"QA Haferdrink","product_id":pid,
            "qty":"1500 ml","qty_number":1500,"inventory_unit":"conf","default_quantity":1000,"package_unit":"ml"}]},"dry_run":True})
        row=plan["items"][0]
        assert row["state"]=="partial" and row["missing"]=="200 ml",row
        print("PASS recipe shopping gap: 1500 ml needed, 1300 ml available, 200 ml missing",flush=True)
        # Ambiguous archived text may not become a fabricated numeric demand.
        plan=post("recipe_shopping_add",{"recipe":{"title":"QA","ingredients":[{"name":"QA Unknown",
            "qty":"1/2 l","qty_number":.5,"recipe_qty_unverified":True}]},"dry_run":False})
        row=plan["items"][0]
        assert row["need"]=="" and row["missing"]=="" and not row["selected"] and plan["summary"]["added"]==0,row
        print("PASS ambiguous recipe pack text never auto-adds a guessed shopping amount",flush=True)

        with sqlite3.connect(q/"data/evershelf.db") as db:
            assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"
    finally:s.close()
