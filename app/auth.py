from datetime import datetime, timedelta, timezone
import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from .errors import APIError, require

bearer = HTTPBearer(auto_error=False)
ROLES = {"customer", "restaurant", "rider", "admin"}

def issue(actor_id, role, settings):
    return jwt.encode({
        "sub": actor_id, "role": role, "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc)+timedelta(days=2),
        "iss": "tomato-live"
    }, settings.jwt_secret, algorithm="HS256")

def current_actor(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if credentials is None:
        raise APIError(401,"UNAUTHENTICATED","Bearer token required")
    try:
        claims = jwt.decode(credentials.credentials, request.app.state.settings.jwt_secret,
                            algorithms=["HS256"], issuer="tomato-live", options={"require":["sub","role","exp","iat","iss"]})
    except jwt.PyJWTError:
        raise APIError(401,"INVALID_TOKEN","Invalid or expired token")
    with request.app.state.db.read() as c:
        row = c.execute("SELECT * FROM actors WHERE id=?",(claims["sub"],)).fetchone()
    require(row and row["role"]==claims["role"] and row["role"] in ROLES,401,"INVALID_TOKEN","Unknown actor")
    return dict(row)

def role(actor, *roles):
    require(actor["role"] in roles,403,"FORBIDDEN","Role cannot perform this operation")
