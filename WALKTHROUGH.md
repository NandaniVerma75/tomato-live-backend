# 20-minute technical walkthrough preparation

## 30-second introduction
"I built Tomato Live, a backend-first food delivery system using FastAPI, SQLite WAL with a spatial RTree, a durable dispatch queue, JWT role authorization, signed payments, SSE tracking, and a grounded order support agent. I focused on correctness under concurrent order creation, payment retries and rider assignment."

## Explain files
- app/main.py: routes and dependency injection; lifespan starts background worker.
- app/db.py: tables, indexes, triggers and read/write context managers.
- app/auth.py: JWT issuer, decoder and role checks.
- app/schemas.py: input validation.
- app/orders.py: state machine, idempotency, money, distance ETA and serialization.
- app/dispatch.py: worker, spatial candidate selection, offers, accept and capacity.
- app/payments.py: raw body HMAC verification, timestamps, event deduplication.
- app/tracking.py: SSE snapshots, persisted event replay and heartbeats.
- app/support.py: authorized order-data tool and deterministic delay classifier; optional model tool selection.
- app/limiter.py: per-actor token buckets.
- tests/test_integration.py and scripts/simulate.py: correctness and load exercise.

## Questions to practice
1. Why not dispatch in the HTTP route?
   READY must return quickly; inserting a job in the same transaction means the request never performs nearest-rider selection, and a process crash cannot lose the job.
2. What prevents double assignment?
   BEGIN IMMEDIATE serializes check and write. One pending and one accepted offer per order have database unique indexes. Acceptance requires an unassigned READY order.
3. How does capacity work?
   Count current READY/PICKED_UP assignments + unexpired pending offers. Pending offers reserve slots. Accept atomically replaces one reservation with one active assignment.
4. Why RTree?
   It indexes spatial bounds rather than scanning every rider; after bounding-box candidate retrieval calculate exact Haversine distance.
5. What about a rider who disappears?
   Server receipt time defines freshness. A ping older than 60 s makes the rider ineligible for a new offer; expired pending offers are retried.
6. How does idempotency differ for order and payment?
   Order key belongs to customer and has canonical request fingerprint. Payment event ID is globally unique with raw body hash. Concurrent attempts are serialized and effects occur once.
7. How do you secure JWT and webhooks?
   Verify signature, issuer, expiry and underlying actor role; check resource ownership. Payment uses HMAC over exact body and timestamp with constant-time comparison and replay detection.
8. What does SSE send?
   Initial snapshot, changed location/status/ETA and events, heartbeat, reconnect cursor. SSE is one-way from server to viewer.
9. How does support avoid hallucinations?
   Only authorized order tool results and deterministic delay labels can enter final answer. A configured model can select an allowlisted tool; no model writes factual status.
10. How would you scale beyond this?
    Single SQLite writer is the tradeoff. Use Postgres row locks or serializable reservation transactions, PostGIS or Redis GEO, outbox/Redis queue, Redis pubsub for SSE, distributed rate limits, and traffic-aware routing. Benchmark before claiming production throughput.
11. Why no frontend?
    Brief says frontend optional and tests API; prioritizing API correctness and docs.
12. How to demo end-to-end?
    Run /docs, create actors, create order (try same key), send signed payment, ACCEPTED, READY, poll rider, accept, track, ping, PICKED_UP, DELIVERED, ask support. Show test and simulator output. Never claim a deployment or benchmark you have not run.
