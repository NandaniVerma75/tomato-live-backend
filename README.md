# Tomato Live — food delivery dispatch backend

A backend-first implementation for the India AI Open Round 2 brief. The API is the product; no frontend is needed. FastAPI exposes Swagger/OpenAPI at `/docs`, `/openapi.json`. The service runs as one deployable with a separate asynchronous queue worker and database-backed SSE tracking.

## Architecture

```mermaid
flowchart LR
  C[Customer] --> API[FastAPI / JWT]
  R[Restaurant] --> API
  D[Rider: location and offers] --> API
  P[Mock payment provider] --> API
  API --> DB[(SQLite WAL + RTree)]
  DB --> Q[Durable dispatch jobs]
  Q --> W[Async dispatch worker]
  W --> DB
  DB --> SSE[Realtime SSE gateway]
  SSE --> C
  API --> S[Support tool router]
  S --> DB
```

SQLite uses WAL mode, parameterized SQL, integer money values and a spatial RTree. A database-backed queue is enough for the single-service version and makes both job scheduling and READY transitions atomic. No dispatch selection or offering occurs within the HTTP request. It is not a multi-region production architecture.

## Run locally (Windows PowerShell)

Use Python 3.11+ (tested on 3.12). In the extracted folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:JWT_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
$env:ENABLE_EVAL_ACTORS = "true"
$env:PAYMENT_WEBHOOK_SECRET = "whsec_aiopen_r2_test"
$env:DATABASE_PATH = "data/tomato.sqlite3"
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe -m pip install -r requirements.txt` and `.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000` instead.

Open http://localhost:8000/docs. Health endpoint: http://localhost:8000/health.

Linux/macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export ENABLE_EVAL_ACTORS=true
export JWT_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test
export DATABASE_PATH=data/tomato.sqlite3
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Configuration is through environment variables. `.env.example` documents values (it is not automatically loaded by the app). Never commit real secrets or database contents.

## API contract

All protected routes use `Authorization: Bearer <token>`. Evaluation actors have JWTs valid for two days. IDs are strings. Money is decimal currency units externally (e.g. 250.50) and integer minor units internally.

| Method | Path | Authentication / body |
|---|---|---|
| GET | `/health` | Public health check |
| POST | `/api/eval/actors` | Public only with `ENABLE_EVAL_ACTORS=true`; seed actors |
| POST | `/api/orders` | Customer JWT, `Idempotency-Key`, order JSON |
| POST | `/api/orders/{id}/status` | Role/ownership based, `{"status":"ACCEPTED"}` |
| POST | `/api/riders/{id}/location` | Own rider JWT, `{"lat":23.34,"lng":85.31}` |
| GET | `/api/riders/{id}/offers` | Own rider JWT |
| POST | `/api/riders/{id}/offers/{offerId}/accept` | Own rider JWT, empty body |
| GET | `/api/orders/{id}` | Customer, restaurant, assigned rider, admin |
| GET | `/api/orders/{id}/track` | Authorized order actor; SSE stream |
| POST | `/api/payments/webhook` | Signed provider request |
| POST | `/api/support/ask` | Authorized order actor, order ID and question |
| POST | `/api/auth/admin` | Configured bootstrap secret, returns admin JWT |
| POST | `/api/admin/actors` | Admin JWT, seed actors |
| GET | `/api/ops/delays` | Admin JWT, current delay categories |

Errors follow one envelope: `{"error":{"code":"ILLEGAL_TRANSITION","message":"Cannot change PLACED to READY"}}`. Invalid requests include field-level validation details; unauthenticated 401, unauthorized 403, conflicts 409, invalid input 422, rate limit 429.

### 1. Evaluation actor hook (exact brief)

POST `/api/eval/actors`:

```json
{"riders":3,"restaurants":1,"customers":1,"near":{"lat":23.34,"lng":85.31},"rider_capacity":2}
```

Response has `riders: [{"id","token","capacity"}]`, `restaurants: [{"id","token"}]`, `customers: [{"id","token"}]`. Actors are seeded near the origin; rider last-seen starts now. Send location pings to maintain online state. This testing route is disabled by default. For a deployed test environment, turn it on; for production, turn it off and use admin provisioning. No private payment account is involved.

### 2. Create order

POST `/api/orders` with customer JWT and header `Idempotency-Key: demo-unique-order-001`.

```json
{
  "restaurant_id":"<restaurant id>",
  "items":[{"name":"Paneer bowl","quantity":1,"price":250}],
  "total":250,
  "pickup":{"lat":23.34,"lng":85.31},
  "delivery":{"lat":23.35,"lng":85.32}
}
```

`pickup` and `delivery` default to the seeded restaurant and customer locations. `total` may be omitted when every item has price/quantity. This is a mock provider and no real menu/catalog pricing exists. The server validates positive amounts and verifies payment equality. Coordinates can also use `latitude/longitude`; common camelCase and flat-location aliases are supported (see schemas.py). Returns 201 and a JSON order including `id,status,total,paid,rider_id,rider_location,eta_seconds`. Replaying the same key with identical normalized data returns 200 and the same ID; different data returns 409. Keys are scoped to a customer.

### 3. Signed payment

Order remains PLACED until payment is recorded AND the restaurant explicitly accepts. Sign the exact bytes sent in the HTTP body (not a reserialized JSON object). Example Python:

```python
import hashlib, hmac, json, time, uuid, httpx

order_id = "PASTE_ORDER_ID"
body = json.dumps({
    "id": str(uuid.uuid4()),
    "type": "payment.succeeded",
    "data": {"order_id": order_id, "amount": 250}
}, separators=(",", ":")).encode()
t = str(int(time.time()))
secret = "whsec_aiopen_r2_test"
signature = hmac.new(secret.encode(), t.encode()+b"."+body, hashlib.sha256).hexdigest()
r = httpx.post("http://localhost:8000/api/payments/webhook", content=body,
               headers={"X-Signature":f"t={t},v1={signature}", "Content-Type":"application/json"})
print(r.status_code, r.json())
```

The server verifies HMAC-SHA256 in constant time, timestamp within ±300 seconds, JSON schema and exact order total. A duplicate event ID and identical bytes are acknowledged with `duplicate: true, processed: false` (no repeated effect). Reused event ID with different bytes returns 409; forged or stale signatures return 401. Payment events and order changes share one transaction. Test secret is deliberately public for the challenge only; replace it for real environments.

### 4. Order state machine

```
PLACED --paid + restaurant--> ACCEPTED --restaurant--> READY
READY --assigned rider--> PICKED_UP --assigned rider--> DELIVERED
PLACED / ACCEPTED / READY --owner/restaurant/admin--> CANCELLED
```

Use `POST /api/orders/{id}/status` with `{"status":"ACCEPTED"}`, then `{"status":"READY"}` as restaurant. Illegal transitions are 409. Customer cannot advance the restaurant/rider status. Pickup/delivery require an assigned rider. Cancellation before pickup frees any rider capacity and removes pending offers. Mock payments are not refunded automatically.

### 5. Rider dispatch

A successful READY transition writes a dispatch job in the same transaction. The background async loop scans due jobs about every 250ms and executes each atomic dispatch transaction outside request handling.

* An RTree bounding box query limits spatial candidates; exact Haversine distance ranks candidates inside 8 km (configurable).
* Riders with last ping 60 seconds or older are excluded.
* The closest online rider with free capacity receives a pending offer valid 30 seconds.
* A pending offer reserves a capacity slot. Active READY/PICKED_UP orders plus live pending offers must not exceed rider capacity.
* Accept validates ownership, expiry, online state, active order and available capacity in the same transaction. One accepted offer per order is enforced by a partial unique index. Repeat accepted-offer requests from the same rider are harmless.
* Expired offers are skipped for at least 120 seconds (or four offer TTLs), allowing the worker to try the next eligible rider. If no candidate, retry after 1s.
* On crash before commit, both the job and its effects roll back; on commit, the next due time persists. Multiple worker threads sharing the same database cannot claim the same order concurrently because SQLite uses `BEGIN IMMEDIATE`.

Read offers using `GET /api/riders/{id}/offers`, response `{"offers":[{"offer_id":"...","order_id":"...","expires_at":...}]}`. Accept via the exact required route. Then use the assigned rider JWT for PICKED_UP and DELIVERED. Capacity supports two concurrent orders, but route-optimized multi-stop batching is not implemented.

### 6. Live tracking (SSE)

Run in a terminal:

```bash
curl -N -H "Authorization: Bearer CUSTOMER_TOKEN" http://localhost:8000/api/orders/ORDER_ID/track
```

Windows PowerShell: use `curl.exe -N` instead of `curl`. The first SSE data frame is a snapshot:

```text
id: 5
data: {"type":"tracking","order_id":"...","id":"...","status":"PICKED_UP","rider_id":"...","rider_location":{"lat":23.35,"lng":85.32,"last_seen":1735000000,"online":true},"eta_seconds":75,"eta":75}
```

Illustrative payload above omits other order fields. Status and assignment events have `type`, `order_id`, and event fields, followed by changed tracking snapshots. The server checks data every 350ms, emits only changes and sends heartbeats every 10s. Clients may reconnect with `Last-Event-ID` to replay durable order events. Each rider ping updates the latest location. ETA combines distance to pickup (if needed) and dropoff, a 1.25 road detour multiplier, assumed 20 km/h speed and 60-second pickup overhead. ETA is null for no recent location/assignment; delivered ETA is 0. This is distance-based, not traffic/map routing.

### 7. Support agent

POST `/api/support/ask` with the customer JWT:

```json
{"order_id":"<order id>","question":"Where is my order and why is it late?"}
```

Returns answer, actual status, ETA, location, structured `delay_reason`, tool call trace and router type. An allowlisted tool `get_order_status` reads real order data; `classify_delay` maps evidence to categories like `PAYMENT_PENDING`, `FOOD_PREPARATION`, `RIDER_UNASSIGNED`, `RIDER_LOCATION_STALE`, `PICKUP_PENDING`. This service does not claim traffic or another unobserved cause. There is no promised SLA in the brief, so these are current delay-stage classifications, not measured lateness against a promised arrival.

Default: deterministic question routing, no paid API key needed. Optional actual LLM routing: configure `LLM_API_KEY`, `LLM_MODEL` and `LLM_BASE_URL` for a compatible chat-completions tool-calling model; the model chooses only an allowlisted tool. The server binds order ID from the authorized request, executes the tool and constructs answers from database fields. Invalid model output or model outage falls back to rules; model never invents the final status.

### Bonus: rate limits

Location and support endpoints have thread-safe per-actor token buckets. Location: 120 requests burst, replenishes 120/minute; support: 30 burst, 30/minute. They return consistent 429 errors. Enable/disable with `ENABLE_RATE_LIMITS` (default true). This is intentionally a single-replica limiter, not distributed protection.

## Tests and simulator

```bash
python -m unittest discover -s tests -v
```

Integration tests cover authentication, ownership, identical/conflicting idempotency keys, forged/stale/mismatched payments, concurrent replay, state machine, nearest rider, parallel dispatch and accept, capacity release, expired offer retry, offline detection, ETA changes and grounded support.

In a second terminal with the server running and eval flag enabled:

```bash
python scripts/simulate.py
python scripts/simulate.py --base http://localhost:8000 --orders 300 --riders 100
```

Default simulator seeds 100 riders and 200 orders. It pings riders every 5 s, signs mock payments, advances READY, polls offers, accepts offers and advances pickup and delivery (delivery time is artificially accelerated). It checks unique assignment and active capacity and prints a JSON summary. Do not run against production/customer data. Use a fresh local database for clean independent runs.

## Deploy

### GitHub

Create a new **public** GitHub repository after the brief unlocked; e.g. `tomato-live-backend`. Create it empty (no README). Run from this directory:

```bash
git init
git add .
git commit -m "Build reliable Tomato Live dispatch backend"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/tomato-live-backend.git
git push -u origin main
```

Do not publish `.env`, credentials or SQLite files. The supplied GitHub Actions workflow runs integration tests.

### Render (single instance / Python)

Connect the new public repository as a Python web service. The included `render.yaml` gives a Blueprint option; or configure manually:

* Build command: `pip install -r requirements.txt`
* Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`
* Health check: `/health`
* Environment: `JWT_SECRET` a random 32+ character secret; `ENABLE_EVAL_ACTORS=true`; `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`; `DATABASE_PATH=data/tomato.sqlite3`; `ENABLE_RATE_LIMITS=true`.
* For persistent storage on a host that supports it, mount a writable persistent disk at `/var/data` and set `DATABASE_PATH=/var/data/tomato.sqlite3`. A free ephemeral-filesystem deployment may lose orders on restart/redeploy and may cold-start: warm the service before evaluation. Do not use multiple replicas with separate local databases.

After deploy, test `https://YOUR_SERVICE.onrender.com/health`, `/docs`, and run the simulator against the actual base URL. Make sure the endpoint is publicly reachable and eval flag remains enabled until judging ends.

### Docker

```bash
docker build -t tomato-live .
docker run --rm -p 8000:8000 -v tomato-data:/data -e ENABLE_EVAL_ACTORS=true -e JWT_SECRET=REPLACE_WITH_LONG_RANDOM_SECRET -e PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test tomato-live
```

## Design tradeoffs and next steps

* SQLite WAL with a local persistent volume and RTree is intentionally simple and transactionally safe for this single-city challenge. It has one writer, so horizontal production scale should migrate orders/outbox/offer reservations to PostgreSQL/PostGIS and Redis GEO/streams or similar. Add benchmark results for the actual deployment before claiming 50k orders/day support.
* Database-backed SSE is cross-worker on the same database, with polling overhead; add Redis pub/sub for larger subscriber counts. It is not road-network navigation.
* Staff provisioning is admin-only or eval hook; actual account registration/password/OTP and menu/catalog service are out of scope. Evaluation seed and payment test secret must not be used in real production.
* The default support router is rules-based; the optional LLM is only intent selection. No speculative text generation.
* API authorization uses a Bearer token on SSE; browser-native EventSource cannot send arbitrary Authorization headers, so use fetch streaming or an authenticated SSE library if adding a frontend.
* Explicit route batching and surge pricing are not implemented.

## Recorded local verification

See [TEST_RESULTS.md](TEST_RESULTS.md) for actual development measurements. An HTTP simulator run delivered 300/300 mocked orders with 100 riders in 52.89 seconds, no reported double assignments and peak capacity 2. A separate HTTP SSE smoke test verified ETA movement and delivery completion. Run `python scripts/smoke_sse.py` on a clean evaluation-enabled server. Results are not a cloud benchmark.
