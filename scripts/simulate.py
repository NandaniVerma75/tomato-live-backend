"""Exercise the real HTTP API. Usage: python scripts/simulate.py --base http://localhost:8000."""
import argparse
import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid
from collections import defaultdict
import httpx

def auth(a):
    return {"Authorization":"Bearer "+a["token"]}

async def run(args):
    start=time.monotonic()
    rng=random.Random(42)
    failed=[]
    ids=[]
    assignments={}
    active=defaultdict(set)
    delivered=set()
    max_load=0
    stop=asyncio.Event()
    sem=asyncio.Semaphore(40)
    async with httpx.AsyncClient(base_url=args.base.rstrip("/"),
        timeout=20,trust_env=False,limits=httpx.Limits(max_connections=100,max_keepalive_connections=50)) as client:
        async def request(method,path,expected=(200,),**kwargs):
            async with sem:
                r=await client.request(method,path,**kwargs)
            if r.status_code not in expected:
                raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:250]}")
            return r
        near={"lat":23.34,"lng":85.31}
        actors=(await request("POST","/api/eval/actors",json={"riders":args.riders,
            "restaurants":min(10,args.orders),"customers":min(100,args.orders),
            "near":near,"rider_capacity":2})).json()
        async def create(i):
            customer=actors["customers"][i%len(actors["customers"])]
            restaurant=actors["restaurants"][i%len(actors["restaurants"])]
            key=str(uuid.uuid4())
            order=(await request("POST","/api/orders",expected=(201,200),
                headers={**auth(customer),"Idempotency-Key":key},
                json={"restaurant_id":restaurant["id"],"total":250,"items":[{"name":"meal","quantity":1,"price":250}],
                    "delivery":{"lat":near["lat"]+rng.uniform(-.02,.02),"lng":near["lng"]+rng.uniform(-.02,.02)}})).json()
            oid=order["id"];ids.append(oid)
            event={"id":"evt-"+key,"type":"payment.succeeded","data":{"order_id":oid,"amount":250}}
            raw=json.dumps(event,separators=(",",":")).encode()
            t=str(int(time.time()))
            sig=hmac.new(args.secret.encode(),t.encode()+b"."+raw,hashlib.sha256).hexdigest()
            await request("POST","/api/payments/webhook",content=raw,headers={"X-Signature":f"t={t},v1={sig}","Content-Type":"application/json"})
            for state in ("ACCEPTED","READY"):
                await request("POST",f"/api/orders/{oid}/status",headers=auth(restaurant),json={"status":state})

        async def rider_loop(r):
            nonlocal max_load
            rid=r["id"]; headers=auth(r)
            lat=near["lat"]+rng.uniform(-.018,.018);lng=near["lng"]+rng.uniform(-.018,.018)
            last_ping=0
            to_deliver={}
            while not stop.is_set():
                now=time.monotonic()
                if now-last_ping>=5:
                    lat+=rng.uniform(-.001,.001);lng+=rng.uniform(-.001,.001)
                    await request("POST",f"/api/riders/{rid}/location",headers=headers,json={"lat":lat,"lng":lng})
                    last_ping=now
                for oid,due in list(to_deliver.items()):
                    if now>=due:
                        await request("POST",f"/api/orders/{oid}/status",headers=headers,json={"status":"DELIVERED"})
                        delivered.add(oid);active[rid].discard(oid);del to_deliver[oid]
                offers=(await request("GET",f"/api/riders/{rid}/offers",headers=headers)).json()["offers"]
                for f in offers:
                    oid=f["order_id"]
                    reply=await request("POST",f"/api/riders/{rid}/offers/{f['offer_id']}/accept",expected=(200,409),headers=headers)
                    if reply.status_code==409:continue
                    if oid in assignments and assignments[oid]!=rid:raise AssertionError("DOUBLE ASSIGNMENT")
                    assignments[oid]=rid
                    active[rid].add(oid);max_load=max(max_load,len(active[rid]))
                    if len(active[rid])>r["capacity"]:raise AssertionError("CAPACITY VIOLATION")
                    await request("POST",f"/api/orders/{oid}/status",headers=headers,json={"status":"PICKED_UP"})
                    to_deliver[oid]=time.monotonic()+args.delivery_seconds
                await asyncio.sleep(.25)
        async def safe_loop(r):
            try:await rider_loop(r)
            except Exception as exc:failed.append(str(exc));stop.set()
        riders=[asyncio.create_task(safe_loop(r)) for r in actors["riders"]]
        try:
            for i in range(0,args.orders,40):
                await asyncio.gather(*(create(j) for j in range(i,min(i+40,args.orders))))
            while len(delivered)<args.orders and not stop.is_set() and time.monotonic()-start<args.timeout:
                await asyncio.sleep(.25)
        finally:
            stop.set();await asyncio.gather(*riders,return_exceptions=True)
        result={"orders":len(ids),"unique_assignments":len(assignments),"delivered":len(delivered),
            "peak_rider_load":max_load,"elapsed_seconds":round(time.monotonic()-start,2),
            "violations":failed}
        print(json.dumps(result,indent=2))
        return 0 if len(delivered)==args.orders and not failed else 1

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--base",default="http://127.0.0.1:8000")
    parser.add_argument("--riders",type=int,default=100)
    parser.add_argument("--orders",type=int,default=200)
    parser.add_argument("--delivery-seconds",type=float,default=1.0,help="Accelerated delivery time for simulation only")
    parser.add_argument("--timeout",type=int,default=120)
    parser.add_argument("--secret",default="whsec_aiopen_r2_test")
    raise SystemExit(asyncio.run(run(parser.parse_args())))
