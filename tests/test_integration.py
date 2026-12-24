import concurrent.futures
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app
from app.dispatch import dispatch_one
from app.tracking import read_tracking

def auth(actor):
    return {"Authorization":"Bearer "+actor["token"]}

def signed_event(order,event_id="evt-1",amount=None,timestamp=None,secret="whsec_aiopen_r2_test"):
    raw=json.dumps({"id":event_id,"type":"payment.succeeded","data":{"order_id":order["id"],"amount":order["total"] if amount is None else amount}},separators=(",",":")).encode()
    t=int(time.time()) if timestamp is None else timestamp
    sig=hmac.new(secret.encode(),str(t).encode()+b"."+raw,hashlib.sha256).hexdigest()
    return raw,{"X-Signature":f"t={t},v1={sig}","Content-Type":"application/json"}

class Integration(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.settings=replace(Settings.from_env(),db_path=str(Path(self.directory.name)/"test.sqlite"),eval_enabled=True,
                              offer_ttl=0.8,offline_after=60,poll=0.02,radius_km=5,llm_key="",llm_model="")
        self.app=create_app(self.settings)
        self.cm=TestClient(self.app)
        self.client=self.cm.__enter__()
        response=self.client.post("/api/eval/actors",json={"riders":2,"restaurants":1,"customers":2,"near":{"lat":23.34,"lng":85.31},"rider_capacity":1})
        self.assertEqual(response.status_code,200,response.text)
        self.actors=response.json()
        self.riders=self.actors["riders"]
        self.restaurant=self.actors["restaurants"][0]
        self.customer=self.actors["customers"][0]

    def tearDown(self):
        self.cm.__exit__(None,None,None)
        self.directory.cleanup()

    def create(self,key="one",customer=None,total=240):
        return self.client.post("/api/orders",headers={**auth(customer or self.customer),"Idempotency-Key":key},
            json={"restaurant_id":self.restaurant["id"],"total":total,"items":[{"name":"meal","quantity":1}],
                  "delivery":{"lat":23.35,"lng":85.32}})

    def status(self,o,status,actor=None):
        return self.client.post(f"/api/orders/{o['id']}/status",headers=auth(actor or self.restaurant),json={"status":status})

    def pay(self,order,event_id="evt-1",**kwargs):
        raw,headers=signed_event(order,event_id,**kwargs)
        return self.client.post("/api/payments/webhook",content=raw,headers=headers)

    def location(self,rider,lat,lng):
        return self.client.post(f"/api/riders/{rider['id']}/location",headers=auth(rider),json={"lat":lat,"lng":lng})

    def offers(self,rider):
        r=self.client.get(f"/api/riders/{rider['id']}/offers",headers=auth(rider))
        self.assertEqual(r.status_code,200,r.text)
        return r.json()["offers"]

    def ready(self,key):
        r=self.create(key)
        self.assertIn(r.status_code,(200,201),r.text)
        o=r.json()
        self.assertEqual(self.pay(o,"evt-"+key).status_code,200)
        self.assertEqual(self.status(o,"ACCEPTED").status_code,200)
        self.assertEqual(self.status(o,"READY").status_code,200)
        return o

    def wait_offers(self,rider,order_id=None,timeout=3):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            offers=self.offers(rider)
            found=[f for f in offers if order_id is None or f["order_id"]==order_id]
            if found:return found
            time.sleep(.025)
        self.fail("No offer before timeout")

    def accept(self,rider,offer):
        return self.client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",headers=auth(rider))

    def test_auth_idempotency_payment_and_state(self):
        self.assertEqual(self.client.post("/api/orders",json={}).status_code,401)
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            replies=list(pool.map(lambda _:self.create("same"),range(12)))
        self.assertTrue(all(r.status_code in (200,201) for r in replies),[r.text for r in replies])
        self.assertEqual(len({r.json()["id"] for r in replies}),1)
        self.assertEqual(sum(r.status_code==201 for r in replies),1)
        o=replies[0].json()
        self.assertEqual(self.create("same",total=100).status_code,409)
        self.assertEqual(self.status(o,"ACCEPTED").status_code,409)
        self.assertEqual(self.status(o,"READY").status_code,409)
        self.assertEqual(self.pay(o,secret="forged").status_code,401)
        self.assertEqual(self.pay(o,timestamp=int(time.time())-601).status_code,401)
        self.assertEqual(self.pay(o,amount=1).status_code,409)
        raw,headers=signed_event(o)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            events=list(pool.map(lambda _:self.client.post("/api/payments/webhook",content=raw,headers=headers),range(8)))
        self.assertTrue(all(r.status_code==200 for r in events))
        self.assertEqual(sum(r.json()["processed"] for r in events),1)
        self.assertEqual(self.status(o,"ACCEPTED",self.customer).status_code,403)
        self.assertEqual(self.status(o,"ACCEPTED").status_code,200)
        self.assertEqual(self.client.get(f"/api/orders/{o['id']}",headers=auth(self.actors["customers"][1])).status_code,403)
        self.assertEqual(self.status(o,"CANCELLED",self.customer).status_code,200)
        self.assertEqual(self.status(o,"READY").status_code,409)

    def test_nearest_capacity_race_and_tracking(self):
        a,b=self.riders
        self.location(a,23.34,85.31)
        self.location(b,23.35,85.32)
        o1=self.ready("first")
        offer=self.wait_offers(a,o1["id"])[0]
        # Independent parallel workers and API acceptance calls all contend on DB writes.
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            responses=list(pool.map(lambda _:self.accept(a,offer),range(12)))
        self.assertTrue(all(r.status_code==200 for r in responses),[r.text for r in responses])
        self.assertTrue(all(r.json()["rider_id"]==a["id"] for r in responses))
        o2=self.ready("second")
        offer2=self.wait_offers(b,o2["id"])[0]
        self.assertEqual(self.accept(b,offer2).status_code,200)
        o3=self.ready("third")
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(lambda _:dispatch_one(self.app.state.db,self.settings),range(20)))
        self.assertEqual(self.offers(a),[])
        self.assertEqual(self.offers(b),[])
        with self.app.state.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM offers WHERE state='ACCEPTED'").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM offers WHERE state='ACCEPTED' AND order_id=?",(o1["id"],)).fetchone()[0],1)
        self.assertEqual(self.status(o1,"PICKED_UP",a).status_code,200)
        initial,cur,_=read_tracking(self.app.state.db,self.settings,o1["id"],None)
        self.location(a,23.3498,85.3198)
        subsequent,_,_=read_tracking(self.app.state.db,self.settings,o1["id"],cur)
        self.assertLess(subsequent["eta_seconds"],initial["eta_seconds"])
        self.assertEqual(self.status(o1,"DELIVERED",a).status_code,200)
        self.assertEqual(self.wait_offers(a,o3["id"])[0]["order_id"],o3["id"])
        answer=self.client.post("/api/support/ask",headers=auth(self.customer),json={"order_id":o1["id"],"question":"where is my order?"})
        self.assertEqual(answer.json()["status"],"DELIVERED")
        self.assertEqual(answer.json()["delay_reason"],"NONE")

    def test_expiry_retry_and_offline(self):
        a,b=self.riders
        self.location(a,23.34,85.31)
        self.location(b,23.35,85.32)
        o=self.ready("expire")
        old=self.wait_offers(a,o["id"])[0]
        new=self.wait_offers(b,o["id"],timeout=4)[0]
        self.assertEqual(self.accept(a,old).status_code,409)
        self.assertEqual(self.accept(b,new).status_code,200)
        with self.app.state.db.write() as c:
            c.execute("UPDATE riders SET last_seen=? WHERE id=?",(time.time()-61,a["id"]))
        other=self.ready("offline")
        time.sleep(.12)
        self.assertEqual(self.offers(a),[])
        self.assertEqual(self.offers(b),[])
        self.assertEqual(self.status(o,"CANCELLED",self.customer).status_code,200)
        self.assertEqual(self.wait_offers(b,other["id"])[0]["order_id"],other["id"])

    def test_support_delay_and_validation(self):
        o=self.create("support").json()
        url="/api/support/ask"
        q={"order_id":o["id"],"question":"Why is it late?"}
        reply=self.client.post(url,json=q,headers=auth(self.customer))
        self.assertEqual(reply.status_code,200,reply.text)
        self.assertEqual(reply.json()["delay_reason"],"PAYMENT_PENDING")
        self.assertEqual(reply.json()["status"],"PLACED")
        self.assertTrue(reply.json()["tool_calls"])
        self.assertEqual(self.client.post(url,json=q,headers=auth(self.actors["customers"][1])).status_code,403)
        bad=self.location(self.riders[0],999,0)
        self.assertEqual(bad.status_code,422)
        self.assertEqual(bad.json()["error"]["code"],"VALIDATION_ERROR")

    def test_admin_provisioning_and_disabled_eval(self):
        other=replace(self.settings,db_path=str(Path(self.directory.name)/"admin.sqlite"),
                      eval_enabled=False,admin_secret="test-admin-bootstrap")
        with TestClient(create_app(other)) as client:
            seed={"riders":1,"restaurants":1,"customers":1,"near":{"lat":0,"lng":0},"rider_capacity":2}
            self.assertEqual(client.post("/api/eval/actors",json=seed).status_code,404)
            self.assertEqual(client.post("/api/auth/admin",json={"secret":"bad"}).status_code,401)
            admin=client.post("/api/auth/admin",json={"secret":"test-admin-bootstrap"}).json()
            seeded=client.post("/api/admin/actors",json=seed,headers=auth(admin))
            self.assertEqual(seeded.status_code,200,seeded.text)
            self.assertEqual(client.get("/api/ops/delays",headers=auth(admin)).status_code,200)
            self.assertEqual(client.get("/docs").status_code,200)

    def test_parallel_dispatch_never_overbooks(self):
        orders=[self.ready(f"race-{i}") for i in range(6)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(lambda _:dispatch_one(self.app.state.db,self.settings),range(40)))
        offers=[(r,f) for r in self.riders for f in self.offers(r)]
        self.assertLessEqual(len(offers),2)
        self.assertEqual(len({f["order_id"] for _,f in offers}),len(offers))
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            replies=list(pool.map(lambda pair:self.accept(*pair),offers*8))
        self.assertTrue(all(r.status_code in (200,409) for r in replies))
        with self.app.state.db.read() as c:
            rows=c.execute("SELECT rider_id,COUNT(*) AS n FROM orders WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP') GROUP BY rider_id").fetchall()
            self.assertTrue(all(r["n"]<=1 for r in rows))

if __name__=="__main__":
    unittest.main()
