"""Thread-safe token buckets for noisy endpoints, bounded in memory (single replica)."""
import time
from threading import Lock
from .errors import APIError

class RateLimiter:
    def __init__(self):
        self._lock=Lock()
        self._buckets={}
        self._last_clean=0

    def check(self,actor_id,route,burst,per_minute):
        now=time.monotonic()
        key=(actor_id,route)
        with self._lock:
            if now-self._last_clean>60:
                self._buckets={k:v for k,v in self._buckets.items() if now-v[1]<600}
                self._last_clean=now
            tokens,last=self._buckets.get(key,(float(burst),now))
            tokens=min(burst,tokens+(now-last)*per_minute/60)
            if tokens<1:
                raise APIError(429,"RATE_LIMITED","Request rate exceeded; retry shortly")
            self._buckets[key]=(tokens-1,now)
