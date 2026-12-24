"""Tool-driven support: optional LLM selects a tool; facts and wording stay grounded."""
import logging
import time
import httpx
from .orders import get_order,authorize_order,snapshot

log=logging.getLogger(__name__)
TOOLS={
    "get_order_status":"Read current status, payment, rider and live ETA for this order.",
    "classify_delay":"Classify the evidenced current delay reason for this order."
}

def classify(order,settings,now=None):
    now=time.time() if now is None else now
    state=order["status"]
    if state=="CANCELLED": return "CANCELLED","The order was cancelled."
    if state=="DELIVERED": return "NONE","The order has been delivered."
    if not order["paid"]: return "PAYMENT_PENDING","Payment has not succeeded yet."
    if state=="PLACED": return "RESTAURANT_ACCEPTANCE_PENDING","The restaurant has not accepted the paid order yet."
    if state=="ACCEPTED": return "FOOD_PREPARATION","The restaurant has not marked the food ready yet."
    if state=="READY" and not order["rider_id"]:
        if now-(order["ready_at"] or now)>settings.offer_ttl:
            return "RIDER_UNASSIGNED","The order is ready but no rider has accepted it yet."
        return "DISPATCH_IN_PROGRESS","The order is ready and is waiting for rider acceptance."
    if not order["rider_location"] or not order["rider_location"]["online"]:
        return "RIDER_LOCATION_STALE","The assigned rider has no recent location ping; live ETA is unavailable."
    if state=="READY": return "PICKUP_PENDING","A rider is assigned but pickup is not recorded yet."
    return "IN_TRANSIT","The rider has picked up the order; there is no confirmed cause of lateness."

def select_tool(question,settings):
    fallback="classify_delay" if any(word in question.lower() for word in ("late","delay","slow","reason","why","taking","wait")) else "get_order_status"
    if not(settings.llm_key and settings.llm_model): return fallback,"rules"
    try:
        response=httpx.post(settings.llm_base.rstrip("/")+"/chat/completions",
            headers={"Authorization":"Bearer "+settings.llm_key},
            json={"model":settings.llm_model,"messages":[
                {"role":"system","content":"Choose exactly one available tool based on the user's support question. Never answer directly."},
                {"role":"user","content":question}],
                "tools":[{"type":"function","function":{"name":name,"description":desc,
                          "parameters":{"type":"object","properties":{},"additionalProperties":False}}}
                         for name,desc in TOOLS.items()],
                "tool_choice":"required"},timeout=4)
        response.raise_for_status()
        name=response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"]
        if name in TOOLS: return name,"llm"
    except Exception:
        log.warning("Optional model unavailable; using grounded intent router")
    return fallback,"rules"

def get_order_status(db,settings,actor,order_id):
    with db.read() as c:
        row=get_order(c,order_id)
        authorize_order(row,actor)
        return snapshot(c,row,settings)

def classify_delay(order,settings):
    return classify(order,settings)

def ask(db,settings,actor,body):
    # Authorize BEFORE sending even the question to an optionally configured model.
    with db.read() as c:
        authorize_order(get_order(c,body.order_id),actor)
    tool,router=select_tool(body.question,settings)
    # Tool arguments are server-bound and never supplied by untrusted model output.
    order=get_order_status(db,settings,actor,body.order_id)
    reason,detail=classify_delay(order,settings)
    if tool=="classify_delay":
        answer=f"Your order status is {order['status']}. {detail}"
    else:
        descriptions={
            "PLACED":"Your order has been placed.",
            "ACCEPTED":"The restaurant has accepted your order.",
            "READY":"Your food is ready.",
            "PICKED_UP":"Your rider has picked up the order.",
            "DELIVERED":"Your order has been delivered.",
            "CANCELLED":"Your order has been cancelled.",
        }
        answer=descriptions[order["status"]]+" "+detail
    if order["eta_seconds"] is not None and order["status"]!="DELIVERED":
        answer+=f" Estimated delivery in about {max(1,(order['eta_seconds']+59)//60)} minute(s)."
    elif order["status"] not in {"DELIVERED","CANCELLED"}:
        answer+=" A reliable live ETA is not available yet."
    return {"order_id":order["id"],"answer":answer,"status":order["status"],"delay_reason":reason,
        "eta_seconds":order["eta_seconds"],"rider_location":order["rider_location"],
        "tool_calls":[{"name":"get_order_status","arguments":{"order_id":order["id"]}},
                      {"name":"classify_delay","arguments":{"order_id":order["id"]}}],
        "router":router,"grounded":True}
