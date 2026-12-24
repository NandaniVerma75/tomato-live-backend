"""SSE gateway: cross-process database-backed snapshots plus ordered durable status events."""
import asyncio
import json
import time
from .orders import get_order,snapshot

def read_tracking(db,settings,oid,cursor):
    with db.read() as c:
        c.execute("BEGIN")
        o=get_order(c,oid)
        data=snapshot(c,o,settings)
        if cursor is None:
            cursor=c.execute("SELECT COALESCE(MAX(seq),0) FROM order_events WHERE order_id=?",(oid,)).fetchone()[0]
            events=[]
        else:
            events=c.execute("SELECT * FROM order_events WHERE order_id=? AND seq>? ORDER BY seq LIMIT 100",(oid,cursor)).fetchall()
        return data,cursor,[dict(e) for e in events]

def frame(payload,event_id=None):
    # Default SSE message events work with both EventSource and line parsers.
    return (f"id: {event_id}\n" if event_id is not None else "")+"data: "+json.dumps(payload,separators=(",",":"))+"\n\n"

async def stream(request,oid,db,settings,cursor=None):
    previous=None
    heartbeat=time.monotonic()
    while not await request.is_disconnected():
        data,cursor,events=await asyncio.to_thread(read_tracking,db,settings,oid,cursor)
        for event in events:
            cursor=event["seq"]
            payload=json.loads(event["payload"])
            yield frame({"type":event["kind"],"order_id":oid,"timestamp":event["at"],**payload},cursor)
            heartbeat=time.monotonic()
        if previous!=data:
            yield frame({"type":"tracking","order_id":oid,**data},cursor)
            previous=data
            heartbeat=time.monotonic()
        if time.monotonic()-heartbeat>=10:
            yield ": heartbeat\n\n"
            heartbeat=time.monotonic()
        await asyncio.sleep(0.35)
