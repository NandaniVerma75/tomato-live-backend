"""Order domain: authorization, immutable idempotency, state transitions and ETA."""
import hashlib
import json
import math
import time
import uuid
from decimal import Decimal, InvalidOperation
from .errors import APIError, require
from .auth import role

TERMINAL={"DELIVERED","CANCELLED"}
NEXT={"PLACED":"ACCEPTED","ACCEPTED":"READY","READY":"PICKED_UP","PICKED_UP":"DELIVERED"}

def new_id():
    return str(uuid.uuid4())

def minor_units(amount):
    try:
        value=Decimal(str(amount))*100
        require(value.is_finite() and value==value.to_integral_value() and 0<value<=100_000_000,
                422,"INVALID_AMOUNT","Amount must be positive with at most 2 decimal places")
        return int(value)
    except (InvalidOperation,ValueError,TypeError):
        raise APIError(422,"INVALID_AMOUNT","Invalid amount")

def haversine(lat1,lng1,lat2,lng2):
    p1,p2=math.radians(lat1),math.radians(lat2)
    dlat=p2-p1
    dlng=math.radians(lng2-lng1)
    a=math.sin(dlat/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dlng/2)**2
    return 6371.0088*2*math.asin(math.sqrt(min(1,max(0,a))))

def get_order(c,order_id):
    row=c.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
    require(row,404,"ORDER_NOT_FOUND","Order not found")
    return row

def authorize_order(row,actor):
    allowed=actor["role"]=="admin" or (
        actor["role"]=="customer" and row["customer_id"]==actor["id"]) or (
        actor["role"]=="restaurant" and row["restaurant_id"]==actor["id"]) or (
        actor["role"]=="rider" and row["rider_id"]==actor["id"])
    require(allowed,403,"FORBIDDEN","You cannot access this order")

def add_event(c,order_id,kind,payload=None,now=None):
    c.execute("INSERT INTO order_events(order_id,kind,payload,at) VALUES(?,?,?,?)",
              (order_id,kind,json.dumps(payload or {}),now if now is not None else time.time()))

def queue_dispatch(c,order_id,run_at):
    c.execute("""INSERT INTO dispatch_jobs(order_id,run_at) VALUES(?,?)
                 ON CONFLICT(order_id) DO UPDATE SET run_at=excluded.run_at""",(order_id,run_at))

def total_from_items(items):
    total=Decimal(0)
    require(items,422,"TOTAL_REQUIRED","Provide total or priced items")
    for item in items:
        try:
            qty=Decimal(str(item.get("quantity",item.get("qty",1))))
            price=Decimal(str(item.get("price",item.get("unit_price",item.get("unitPrice")))))
            require(qty.is_finite() and qty==qty.to_integral_value() and 1<=qty<=1000 and price.is_finite() and price>0,
                    422,"INVALID_ITEM","Each item needs positive price and integral quantity")
            minor_units(price)
            total+=qty*price
        except (InvalidOperation,ValueError,TypeError):
            raise APIError(422,"INVALID_ITEM","Each item needs a valid price and quantity")
    return total

def create_order(db,actor,body,key,settings):
    role(actor,"customer")
    require(key and 1<=len(key)<=200,400,"IDEMPOTENCY_KEY_REQUIRED","Provide Idempotency-Key (1–200 characters)")
    require(body.customer_id is None or body.customer_id==actor["id"],403,"FORBIDDEN","Customer identity mismatch")
    total=minor_units(body.total if body.total is not None else total_from_items(body.items))
    # Canonical JSON ensures equivalent decimal/alias inputs use same fingerprint.
    fingerprint=json.dumps({"restaurant_id":body.restaurant_id,"total_minor":total,"items":body.items,
        "pickup":body.pickup.model_dump() if body.pickup else None,
        "delivery":body.delivery.model_dump() if body.delivery else None},sort_keys=True,separators=(",",":"))
    digest=hashlib.sha256(fingerprint.encode()).hexdigest()
    with db.write() as c:
        existing=c.execute("SELECT * FROM orders WHERE customer_id=? AND idempotency_key=?",(actor["id"],key)).fetchone()
        if existing:
            require(existing["request_hash"]==digest,409,"IDEMPOTENCY_CONFLICT","Key already used with different order data")
            return snapshot(c,existing,settings),False
        rest=c.execute("SELECT * FROM actors WHERE id=? AND role='restaurant'",(body.restaurant_id,)).fetchone()
        require(rest,404,"RESTAURANT_NOT_FOUND","Restaurant not found")
        p=(body.pickup.lat,body.pickup.lng) if body.pickup else (rest["lat"],rest["lng"])
        d=(body.delivery.lat,body.delivery.lng) if body.delivery else (actor["lat"],actor["lng"])
        require(None not in p+d,422,"LOCATION_REQUIRED","Pickup and delivery locations are required")
        now=time.time()
        oid=new_id()
        c.execute("""INSERT INTO orders(id,customer_id,restaurant_id,status,total_minor,
                     pickup_lat,pickup_lng,drop_lat,drop_lng,items,created_at,updated_at,idempotency_key,request_hash)
                     VALUES(?,?,?,'PLACED',?,?,?,?,?,?,?,?,?,?)""",
                  (oid,actor["id"],body.restaurant_id,total,*p,*d,json.dumps(body.items),now,now,key,digest))
        add_event(c,oid,"status",{"status":"PLACED"},now)
        return snapshot(c,get_order(c,oid),settings),True

def transition(db,actor,order_id,target,settings):
    target=target.strip().upper()
    if target=="CANCELED": target="CANCELLED"
    with db.write() as c:
        row=get_order(c,order_id)
        authorize_order(row,actor)
        current=row["status"]
        if target in {"ACCEPTED","READY"}: role(actor,"restaurant","admin")
        elif target in {"PICKED_UP","DELIVERED"}: role(actor,"rider","admin")
        elif target=="CANCELLED": role(actor,"customer","restaurant","admin")
        else: raise APIError(422,"INVALID_STATUS","Unknown or unsupported target status")
        if target=="CANCELLED":
            require(current in {"PLACED","ACCEPTED","READY"},409,"ILLEGAL_TRANSITION","Cannot cancel after pickup or completion")
            # A READY assigned order can still cancel before pickup, freeing capacity.
        else:
            require(NEXT.get(current)==target,409,"ILLEGAL_TRANSITION",f"Cannot change {current} to {target}")
        if target=="ACCEPTED":
            require(row["paid"],409,"PAYMENT_REQUIRED","Payment has not succeeded")
        if target in {"PICKED_UP","DELIVERED"}:
            require(row["rider_id"],409,"RIDER_REQUIRED","Order has no assigned rider")
        now=time.time()
        c.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?",(target,now,order_id))
        if target=="READY":
            c.execute("UPDATE orders SET ready_at=? WHERE id=?",(now,order_id))
            queue_dispatch(c,order_id,now)
        if target=="CANCELLED":
            c.execute("UPDATE offers SET state='CANCELLED' WHERE order_id=? AND state='PENDING'",(order_id,))
            c.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(order_id,))
        if target in TERMINAL:
            # Releasing capacity should wake eligible queued orders promptly.
            c.execute("UPDATE dispatch_jobs SET run_at=MIN(run_at,?) WHERE order_id IN (SELECT id FROM orders WHERE status='READY' AND rider_id IS NULL) AND NOT EXISTS (SELECT 1 FROM offers WHERE offers.order_id=dispatch_jobs.order_id AND state='PENDING')",(now,))
        add_event(c,order_id,"status",{"status":target},now)
        return snapshot(c,get_order(c,order_id),settings)

def snapshot(c,row,settings,now=None):
    now=time.time() if now is None else now
    location=None
    online=None
    if row["rider_id"] and row["status"] not in TERMINAL:
        r=c.execute("SELECT lat,lng,last_seen FROM riders WHERE id=?",(row["rider_id"],)).fetchone()
        if r:
            online=now-r["last_seen"]<settings.offline_after
            location={"lat":r["lat"],"lng":r["lng"],"last_seen":r["last_seen"],"online":online}
    eta=None
    if row["status"]=="DELIVERED": eta=0
    elif row["status"] in {"READY","PICKED_UP"} and location and online:
        # 20 km/h assumed effective road speed, 1.25 detour factor.
        distance=haversine(row["pickup_lat"],row["pickup_lng"],row["drop_lat"],row["drop_lng"])
        if row["status"]=="READY":
            distance+=haversine(location["lat"],location["lng"],row["pickup_lat"],row["pickup_lng"])
        else:
            distance=haversine(location["lat"],location["lng"],row["drop_lat"],row["drop_lng"])
        eta=max(0,round(distance*1.25/20*3600)+(60 if row["status"]=="READY" else 0))
    return {"id":row["id"],"status":row["status"],"total":row["total_minor"]/100,
        "paid":bool(row["paid"]),"payment_status":"PAID" if row["paid"] else "PENDING",
        "customer_id":row["customer_id"],"restaurant_id":row["restaurant_id"],
        "rider_id":row["rider_id"],"assigned_rider_id":row["rider_id"],
        "pickup":{"lat":row["pickup_lat"],"lng":row["pickup_lng"]},
        "delivery":{"lat":row["drop_lat"],"lng":row["drop_lng"]},
        "items":json.loads(row["items"]),
        "rider_location":location,"eta_seconds":eta,"eta":eta,
        "created_at":row["created_at"],"updated_at":row["updated_at"],"ready_at":row["ready_at"],
        "assigned_at":row["assigned_at"]}
