"""Verify live SSE against a running local service (enable eval actors first)."""
import argparse
import asyncio
import hashlib
import hmac
import json
import time
import uuid
import httpx

def auth(a):
    return {"Authorization":"Bearer "+a["token"]}

async def run(base,secret):
    async with httpx.AsyncClient(base_url=base,timeout=10,trust_env=False) as c:
        async def post(path,**kwargs):
            r=await c.post(path,**kwargs)
            r.raise_for_status()
            return r.json()
        # A distinct origin avoids interference from prior local simulator runs.
        origin={"lat":18.52,"lng":73.85}
        a=await post("/api/eval/actors",json={"riders":1,"restaurants":1,"customers":1,
                    "near":origin,"rider_capacity":2})
        rider=a["riders"][0];customer=a["customers"][0];rest=a["restaurants"][0]
        order=await post("/api/orders",headers={**auth(customer),"Idempotency-Key":str(uuid.uuid4())},
            json={"restaurant_id":rest["id"],"total":200,"delivery":{"lat":18.54,"lng":73.87}})
        oid=order["id"]
        raw=json.dumps({"id":str(uuid.uuid4()),"type":"payment.succeeded","data":{"order_id":oid,"amount":200}},separators=(",",":")).encode()
        t=str(int(time.time()))
        sig=hmac.new(secret.encode(),t.encode()+b"."+raw,hashlib.sha256).hexdigest()
        await post("/api/payments/webhook",content=raw,headers={"X-Signature":f"t={t},v1={sig}"})
        for status in ("ACCEPTED","READY"):
            await post(f"/api/orders/{oid}/status",headers=auth(rest),json={"status":status})
        end=time.monotonic()+5
        while True:
            r=await c.get(f"/api/riders/{rider['id']}/offers",headers=auth(rider));r.raise_for_status()
            offers=[f for f in r.json()["offers"] if f["order_id"]==oid]
            if offers:break
            if time.monotonic()>end:raise RuntimeError("No offer")
            await asyncio.sleep(.1)
        await post(f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",headers=auth(rider))
        await post(f"/api/orders/{oid}/status",headers=auth(rider),json={"status":"PICKED_UP"})
        snapshots=[]
        async with c.stream("GET",f"/api/orders/{oid}/track",headers=auth(customer)) as r:
            r.raise_for_status()
            assert "text/event-stream" in r.headers["content-type"]
            async for line in r.aiter_lines():
                if not line.startswith("data: "):continue
                data=json.loads(line[6:])
                if data.get("type")!="tracking":continue
                snapshots.append(data)
                if len(snapshots)==1:
                    await post(f"/api/riders/{rider['id']}/location",headers=auth(rider),
                               json={"lat":18.5398,"lng":73.8698})
                elif len(snapshots)==2:
                    assert snapshots[1]["eta_seconds"]<snapshots[0]["eta_seconds"]
                    await post(f"/api/orders/{oid}/status",headers=auth(rider),json={"status":"DELIVERED"})
                elif data["status"]=="DELIVERED":
                    assert data["eta_seconds"]==0 and data["rider_location"] is None
                    print(json.dumps({"initial_eta_seconds":snapshots[0]["eta_seconds"],
                        "updated_eta_seconds":snapshots[1]["eta_seconds"],"final_status":data["status"],
                        "final_eta_seconds":data["eta_seconds"],"result":"SSE passed"},indent=2))
                    return
        raise RuntimeError("SSE ended unexpectedly")

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--base",default="http://127.0.0.1:8000")
    p.add_argument("--secret",default="whsec_aiopen_r2_test")
    args=p.parse_args()
    asyncio.run(run(args.base,args.secret))
