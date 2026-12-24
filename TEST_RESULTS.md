# Local verification results

Environment: Python 3.12, single Uvicorn process, local SQLite WAL database. These are development-environment measurements, not results from a public hosting service.

## Integration suite

Command: `python -m unittest discover -s tests -v`

- Admin provisioning / disabled evaluation hook: PASS
- Auth, concurrent idempotent order creation, webhook verification and state machine: PASS
- Offer expiry, next rider and offline detection: PASS
- Nearest rider, capacity release, acceptance race and ETA: PASS
- Parallel dispatch and capacity: PASS
- Grounded support, authorization and validation: PASS

6 tests passed (3.246 seconds in the local run).

## HTTP load simulator

Command: `python scripts/simulate.py --base http://127.0.0.1:8765 --riders 100 --orders 300 --timeout 120`

```json
{
  "orders": 300,
  "unique_assignments": 300,
  "delivered": 300,
  "peak_rider_load": 2,
  "elapsed_seconds": 52.89,
  "violations": []
}
```

This run used mock payments and accelerated one-second delivery completion. It exercises the actual HTTP service and concurrency, not a real food delivery journey. It is not proof of a 50,000-order/day production SLA.

## Live SSE smoke test

Command: `python scripts/smoke_sse.py --base http://127.0.0.1:8766`

```json
{
  "initial_eta_seconds": 690,
  "updated_eta_seconds": 7,
  "final_status": "DELIVERED",
  "final_eta_seconds": 0,
  "result": "SSE passed"
}
```

This checks actual streaming over HTTP and verifies that terminal orders stop exposing live rider coordinates. Optional LLM tool routing was not live-tested because no model API credentials were configured. The deterministic support fallback was tested. The public GitHub repo and cloud deployment must still be created and verified.
