"""Signed raw-body webhooks; replay and amount validation inside atomic transaction."""
import hashlib
import hmac
import time
import re
from pydantic import ValidationError
from .errors import APIError, require
from .orders import add_event,get_order,minor_units
from .schemas import PaymentEvent

def verify_signature(raw,signature,secret,now=None):
    try:
        parts=signature.split(",")
        timestamps=[x.split("=",1)[1] for x in parts if x.startswith("t=")]
        signatures=[x.split("=",1)[1] for x in parts if x.startswith("v1=")]
        if len(timestamps)!=1 or not signatures: raise ValueError()
        t=int(timestamps[0])
    except (ValueError,IndexError,AttributeError):
        raise APIError(401,"INVALID_SIGNATURE","Malformed webhook signature")
    now=time.time() if now is None else now
    require(abs(now-t)<=300,401,"STALE_SIGNATURE","Webhook timestamp outside tolerance")
    expected=hmac.new(secret.encode(),str(t).encode()+b"."+raw,hashlib.sha256).hexdigest()
    require(any(re.fullmatch(r'[0-9a-fA-F]{64}',s) and hmac.compare_digest(expected,s.lower()) for s in signatures),401,"INVALID_SIGNATURE","Webhook signature verification failed")

def process_webhook(db,settings,raw,signature):
    verify_signature(raw,signature,settings.webhook_secret)
    try:
        event=PaymentEvent.model_validate_json(raw)
    except ValidationError:
        raise APIError(422,"INVALID_EVENT","Invalid payment event")
    amount=minor_units(event.data.amount)
    digest=hashlib.sha256(raw).hexdigest()
    with db.write() as c:
        previous=c.execute("SELECT * FROM payment_events WHERE id=?",(event.id,)).fetchone()
        if previous:
            require(previous["order_id"]==event.data.order_id and previous["amount_minor"]==amount and previous["body_hash"]==digest,
                    409,"EVENT_CONFLICT","Event ID previously used with different payload")
            # A provider retry is acknowledged but never reapplied.
            return {"received":True,"duplicate":True,"processed":False}
        o=get_order(c,event.data.order_id)
        require(o["total_minor"]==amount,409,"PAYMENT_AMOUNT_MISMATCH","Payment must equal order total")
        require(o["status"]!="CANCELLED",409,"ORDER_CANCELLED","Cannot pay a cancelled order")
        now=time.time()
        c.execute("INSERT INTO payment_events VALUES(?,?,?,?,?)",(event.id,o["id"],amount,now,digest))
        if not o["paid"]:
            c.execute("UPDATE orders SET paid=1,updated_at=? WHERE id=?",(now,o["id"]))
            add_event(c,o["id"],"payment_succeeded",{"paid":True},now)
        return {"received":True,"duplicate":False,"processed":not bool(o["paid"])}
