import os
from dataclasses import dataclass

def enabled(name: str) -> bool:
    return os.getenv(name, "").lower() in {"1", "true", "yes", "on"}

@dataclass(frozen=True)
class Settings:
    db_path: str
    jwt_secret: str
    webhook_secret: str
    eval_enabled: bool
    radius_km: float
    offer_ttl: float
    offline_after: float
    poll: float
    admin_secret: str
    llm_key: str
    llm_base: str
    llm_model: str

    @classmethod
    def from_env(cls):
        return cls(
            db_path=os.getenv("DATABASE_PATH", "data/tomato.sqlite3"),
            jwt_secret=os.getenv("JWT_SECRET", "dev-only-change-this-secret-before-deploying"),
            webhook_secret=os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"),
            eval_enabled=enabled("ENABLE_EVAL_ACTORS"),
            radius_km=float(os.getenv("DISPATCH_RADIUS_KM", "8")),
            offer_ttl=float(os.getenv("OFFER_TTL_SECONDS", "30")),
            offline_after=float(os.getenv("RIDER_OFFLINE_SECONDS", "60")),
            poll=float(os.getenv("DISPATCH_POLL_SECONDS", "0.25")),
            admin_secret=os.getenv("ADMIN_BOOTSTRAP_SECRET", ""),
            llm_key=os.getenv("LLM_API_KEY", ""),
            llm_base=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
            llm_model=os.getenv("LLM_MODEL", ""),
        )
