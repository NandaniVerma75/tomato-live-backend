"""HTTP/API composition. Dispatch work is never performed in a request handler."""
import asyncio
import hmac
import logging
import time
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from .config import Settings
from .db import Database
from .errors import APIError,require
from .auth import current_actor,issue,role
from .schemas import ActorSeed,CreateOrder,StatusChange,Point,SupportQuestion,AdminLogin
from .orders import new_id,create_order,transition,get_order,authorize_order,snapshot
from .dispatch import worker,list_offers,accept_offer,location_ping
from .payments import process_webhook
from .support import ask,classify
from .tracking import stream
from .limiter import RateLimiter

def create_app(settings=None):
    settings=settings or Settings.from_env()
    db=Database(settings.db_path)
    limiter=RateLimiter()
    rate_limits=os.getenv('ENABLE_RATE_LIMITS','true').lower() in {'true','1','yes'}
    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(db.initialize)
        task=asyncio.create_task(worker(db,settings))
        try:
            yield
        finally:
            task.cancel()
            try: await task
            except asyncio.CancelledError: pass

    app=FastAPI(title="Tomato Live",version="1.0.0",description="Reliable food dispatch, live rider tracking and grounded support.",lifespan=lifespan)
    app.state.db=db
    app.state.settings=settings

    def error(status,code,message,details=None):
        e={"code":code,"message":message}
        if details is not None: e["details"]=details
        return JSONResponse({"error":e},status_code=status)

    @app.exception_handler(APIError)
    async def api_error(request,exc):
        return error(exc.status,exc.code,exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request,exc):
        details=[{"field":".".join(map(str,e["loc"])),"message":e["msg"]} for e in exc.errors()]
        return error(422,"VALIDATION_ERROR","Invalid request",details)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request,exc):
        return error(exc.status_code,"HTTP_ERROR",str(exc.detail))

    @app.exception_handler(Exception)
    async def unexpected(request,exc):
        logging.getLogger(__name__).exception("Unhandled API error",exc_info=exc)
        return error(500,"INTERNAL_ERROR","Unexpected server error")

    @app.get("/")
    def root():
        return {"service":"Tomato Live","docs":"/docs","health":"/health"}

    @app.get("/health")
    @app.get("/healthz",include_in_schema=False)
    def health():
        with db.read() as c:
            c.execute("SELECT 1 FROM actors LIMIT 1")
        return {"status":"ok","queue":"sqlite","location_index":"rtree"}

    def seed(body):
        result={"riders":[],"restaurants":[],"customers":[]}
        now=time.time()
        with db.write() as c:
            for actor_role,count in [("rider",body.riders),("restaurant",body.restaurants),("customer",body.customers)]:
                for i in range(count):
                    aid=new_id()
                    capacity=body.rider_capacity if actor_role=="rider" else 0
                    # Distinct actors; seed origin so tests can immediately ping/move.
                    lat,lng=body.near.lat,body.near.lng
                    c.execute("INSERT INTO actors(id,role,lat,lng,capacity) VALUES(?,?,?,?,?)",(aid,actor_role,lat,lng,capacity))
                    record={"id":aid,"token":issue(aid,actor_role,settings)}
                    if actor_role=="rider":
                        c.execute("INSERT INTO riders(id,lat,lng,last_seen) VALUES(?,?,?,?)",(aid,lat,lng,now))
                        record["capacity"]=capacity
                    result[actor_role+"s"].append(record)
        return result

    @app.post("/api/eval/actors")
    def eval_actors(body:ActorSeed):
        require(settings.eval_enabled,404,"NOT_FOUND","Evaluation endpoint disabled")
        return seed(body)

    @app.post("/api/auth/admin")
    def admin_login(body:AdminLogin):
        require(settings.admin_secret and hmac.compare_digest(body.secret,settings.admin_secret),401,"UNAUTHENTICATED","Invalid admin bootstrap secret")
        aid="tomato-admin"
        with db.write() as c:
            c.execute("INSERT OR IGNORE INTO actors(id,role) VALUES(?,'admin')",(aid,))
        return {"id":aid,"token":issue(aid,"admin",settings)}

    @app.post("/api/admin/actors")
    def admin_actors(body:ActorSeed,actor=Depends(current_actor)):
        role(actor,"admin")
        return seed(body)

    @app.post("/api/orders",status_code=201)
    def place_order(body:CreateOrder,response:Response,actor=Depends(current_actor),
                    idempotency_key:str|None=Header(default=None,alias="Idempotency-Key")):
        data,created=create_order(db,actor,body,idempotency_key,settings)
        if not created:
            response.status_code=200
            response.headers["Idempotent-Replayed"]="true"
        return data

    @app.post("/api/orders/{order_id}/status")
    def change_status(order_id:str,body:StatusChange,actor=Depends(current_actor)):
        return transition(db,actor,order_id,body.status,settings)

    @app.get("/api/orders/{order_id}")
    def read_order(order_id:str,actor=Depends(current_actor)):
        with db.read() as c:
            row=get_order(c,order_id)
            authorize_order(row,actor)
            return snapshot(c,row,settings)

    @app.post("/api/riders/{rider_id}/location")
    def ping(rider_id:str,body:Point,actor=Depends(current_actor)):
        role(actor,"rider","admin")
        require(actor["role"]=="admin" or actor["id"]==rider_id,403,"FORBIDDEN","Cannot update another rider")
        with db.read() as c:
            require(c.execute("SELECT 1 FROM actors WHERE id=? AND role='rider'",(rider_id,)).fetchone(),404,"RIDER_NOT_FOUND","Rider not found")
        if rate_limits: limiter.check(actor["id"],"location",120,120)
        return location_ping(db,settings,rider_id,body)

    @app.get("/api/riders/{rider_id}/offers")
    def offers(rider_id:str,actor=Depends(current_actor)):
        role(actor,"rider","admin")
        require(actor["role"]=="admin" or actor["id"]==rider_id,403,"FORBIDDEN","Cannot view another rider's offers")
        return list_offers(db,rider_id)

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
    def accept(rider_id:str,offer_id:str,actor=Depends(current_actor)):
        role(actor,"rider","admin")
        require(actor["role"]=="admin" or actor["id"]==rider_id,403,"FORBIDDEN","Cannot accept another rider's offer")
        return accept_offer(db,settings,rider_id,offer_id)

    @app.get("/api/orders/{order_id}/track",response_class=StreamingResponse,
             responses={200:{"description":"Live text/event-stream; each data line is JSON","content":{"text/event-stream":{}}}})
    async def track(order_id:str,request:Request,actor=Depends(current_actor),
                    last_event_id:str|None=Header(default=None,alias="Last-Event-ID")):
        def check():
            with db.read() as c: authorize_order(get_order(c,order_id),actor)
        await asyncio.to_thread(check)
        cursor=None
        if last_event_id:
            try:
                cursor=int(last_event_id)
                require(cursor>=0,422,"INVALID_CURSOR","Last-Event-ID must be nonnegative")
            except ValueError:
                raise APIError(422,"INVALID_CURSOR","Last-Event-ID must be an integer")
        return StreamingResponse(stream(request,order_id,db,settings,cursor),
            media_type="text/event-stream",headers={"Cache-Control":"no-cache, no-transform","X-Accel-Buffering":"no"})

    @app.post("/api/payments/webhook")
    async def webhook(request:Request,x_signature:str|None=Header(default=None,alias="X-Signature")):
        raw=await request.body()
        require(len(raw)<=65536,413,"BODY_TOO_LARGE","Payment event too large")
        return await asyncio.to_thread(process_webhook,db,settings,raw,x_signature)

    @app.post("/api/support/ask")
    def support(body:SupportQuestion,actor=Depends(current_actor)):
        if rate_limits: limiter.check(actor["id"],"support",30,30)
        return ask(db,settings,actor,body)

    @app.get("/api/ops/delays")
    def delays(actor=Depends(current_actor)):
        role(actor,"admin")
        with db.read() as c:
            rows=c.execute("SELECT * FROM orders WHERE status NOT IN ('DELIVERED','CANCELLED') ORDER BY created_at LIMIT 500").fetchall()
            result=[]
            for row in rows:
                data=snapshot(c,row,settings)
                reason,evidence=classify(data,settings)
                result.append({"order_id":row["id"],"status":row["status"],"delay_reason":reason,"evidence":evidence})
        return {"orders":result}
    return app

app=create_app()
