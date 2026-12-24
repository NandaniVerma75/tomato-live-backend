"""Queue worker. Offers reserve capacity; acceptance validates atomically."""
import asyncio
import logging
import math
import time
from .errors import require
from .orders import new_id, get_order, haversine, queue_dispatch, add_event, snapshot

log=logging.getLogger(__name__)

def rider_load(c,rider_id,now):
    active=c.execute("SELECT COUNT(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(rider_id,)).fetchone()[0]
    pending=c.execute("SELECT COUNT(*) FROM offers WHERE rider_id=? AND state='PENDING' AND expires_at>?",(rider_id,now)).fetchone()[0]
    return active,pending

def nearest(c,order,settings,now):
    lat,lng=order["pickup_lat"],order["pickup_lng"]
    radius=settings.radius_km
    dlat=radius/110.5
    # Widen longitude bounds towards poles, handling antimeridian.
    dlng=min(180,radius/(111.0*max(0.000001,math.cos(math.radians(min(90,abs(lat)+dlat))))))
    rows=c.execute("""SELECT r.*,a.capacity FROM rider_geo g JOIN riders r ON r.rid=g.rid JOIN actors a ON a.id=r.id
        WHERE g.max_lat>=? AND g.min_lat<=?
        AND (g.max_lng>=? AND g.min_lng<=? OR g.max_lng>=? AND g.min_lng<=? OR g.max_lng>=? AND g.min_lng<=?)
        AND r.last_seen>?
        AND NOT EXISTS(SELECT 1 FROM offers o WHERE o.order_id=? AND o.rider_id=r.id AND o.state='EXPIRED' AND o.created_at>?)
        AND ((SELECT COUNT(*) FROM orders o WHERE o.rider_id=r.id AND o.status IN ('READY','PICKED_UP'))+
             (SELECT COUNT(*) FROM offers f WHERE f.rider_id=r.id AND f.state='PENDING' AND f.expires_at>?)) < a.capacity""",
        (lat-dlat,lat+dlat,lng-dlng,lng+dlng,lng-dlng-360,lng+dlng-360,lng-dlng+360,lng+dlng+360,
         now-settings.offline_after, order["id"], now-max(120,settings.offer_ttl*4),now)).fetchall()
    candidates=[]
    for r in rows:
        distance=haversine(lat,lng,r["lat"],r["lng"])
        if distance<=radius:
            candidates.append((distance,r["id"],r))
    return min(candidates,key=lambda x:(x[0],x[1]))[2] if candidates else None

def dispatch_one(db,settings):
    """Claim and finish one durable job in the SAME transaction; crash rolls back."""
    with db.write() as c:
        now=time.time()
        job=c.execute("SELECT * FROM dispatch_jobs WHERE run_at<=? ORDER BY run_at,order_id LIMIT 1",(now,)).fetchone()
        if not job: return False
        order=get_order(c,job["order_id"])
        oid=order["id"]
        if order["status"]!="READY" or order["rider_id"]:
            c.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(oid,))
            return True
        offer=c.execute("SELECT * FROM offers WHERE order_id=? AND state='PENDING'",(oid,)).fetchone()
        if offer:
            if offer["expires_at"]>now:
                queue_dispatch(c,oid,offer["expires_at"])
                return True
            c.execute("UPDATE offers SET state='EXPIRED' WHERE id=?",(offer["id"],))
            add_event(c,oid,"offer_expired",{},now)
        rider=nearest(c,order,settings,now)
        if rider:
            offer_id=new_id()
            expires=now+settings.offer_ttl
            c.execute("INSERT INTO offers(id,order_id,rider_id,state,created_at,expires_at) VALUES(?,?,?,'PENDING',?,?)",
                (offer_id,oid,rider["id"],now,expires))
            queue_dispatch(c,oid,expires)
            add_event(c,oid,"offer_created",{},now)
        else:
            queue_dispatch(c,oid,now+1.0)
        c.execute("UPDATE dispatch_jobs SET attempts=attempts+1 WHERE order_id=?",(oid,))
        return True

def run_batch(db,settings,limit=100):
    worked=0
    for _ in range(limit):
        if not dispatch_one(db,settings): break
        worked+=1
    return worked

async def worker(db,settings):
    while True:
        try:
            worked=await asyncio.to_thread(run_batch,db,settings)
            await asyncio.sleep(0 if worked==100 else settings.poll)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Dispatch worker failed; durable jobs will be retried")
            await asyncio.sleep(1)

def accept_offer(db,settings,rider_id,offer_id):
    with db.write() as c:
        now=time.time()
        f=c.execute("SELECT * FROM offers WHERE id=? AND rider_id=?",(offer_id,rider_id)).fetchone()
        require(f,404,"OFFER_NOT_FOUND","Offer not found for this rider")
        o=get_order(c,f["order_id"])
        if f["state"]=="ACCEPTED" and o["rider_id"]==rider_id:
            return snapshot(c,o,settings)
        require(f["state"]=="PENDING" and f["expires_at"]>now,409,"OFFER_EXPIRED","Offer is no longer available")
        require(o["status"]=="READY" and not o["rider_id"],409,"ORDER_UNAVAILABLE","Order already assigned or no longer ready")
        r=c.execute("SELECT r.last_seen,a.capacity FROM riders r JOIN actors a ON a.id=r.id WHERE r.id=?",(rider_id,)).fetchone()
        require(r and now-r["last_seen"]<settings.offline_after,409,"RIDER_OFFLINE","Send a fresh location ping")
        active,pending=rider_load(c,rider_id,now)
        require(active<r["capacity"] and active+pending<=r["capacity"],409,"CAPACITY_EXCEEDED","Rider capacity reached")
        c.execute("UPDATE offers SET state='ACCEPTED' WHERE id=?",(offer_id,))
        c.execute("UPDATE orders SET rider_id=?,assigned_at=?,updated_at=? WHERE id=?",(rider_id,now,now,o["id"]))
        c.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(o["id"],))
        add_event(c,o["id"],"rider_assigned",{"rider_id":rider_id,"status":"READY"},now)
        return snapshot(c,get_order(c,o["id"]),settings)

def list_offers(db,rider_id):
    now=time.time()
    with db.read() as c:
        rows=c.execute("SELECT id AS offer_id,order_id,expires_at FROM offers WHERE rider_id=? AND state='PENDING' AND expires_at>? ORDER BY expires_at",(rider_id,now)).fetchall()
    return {"offers":[dict(r) for r in rows]}

def location_ping(db,settings,rider_id,point):
    with db.write() as c:
        now=time.time()
        c.execute("""INSERT INTO riders(id,lat,lng,last_seen) VALUES(?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET lat=excluded.lat,lng=excluded.lng,last_seen=excluded.last_seen""",
            (rider_id,point.lat,point.lng,now))
    return {"id":rider_id,"lat":point.lat,"lng":point.lng,"online":True,"last_seen":now}
