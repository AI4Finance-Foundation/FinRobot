"""
Request logging middleware - tracks all API requests
"""
import time
import json
from typing import Callable
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp


# Request bodies of these endpoints are never stored
NO_BODY_PREFIXES = ("/api/auth/",)

# JSON keys whose values are redacted before a body is stored.
# Matched case-insensitively, ignoring "_" and "-" (so "newPassword" matches "new_password").
SENSITIVE_KEYS = {
    "password", "current_password", "old_password", "new_password", "confirm_password",
    "token", "access_token", "refresh_token", "api_key", "secret", "client_secret",
}
REDACTED = "[REDACTED]"


def _normalize_key(key: str) -> str:
    return key.lower().replace("_", "").replace("-", "")


_SENSITIVE_KEYS_NORMALIZED = {_normalize_key(k) for k in SENSITIVE_KEYS}


def redact_sensitive(value):
    """Return a copy of a decoded JSON value with sensitive keys redacted (nested included)."""
    if isinstance(value, dict):
        return {
            k: REDACTED if isinstance(k, str) and _normalize_key(k) in _SENSITIVE_KEYS_NORMALIZED
            else redact_sensitive(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive(v) for v in value]
    return value


def sanitize_request_body(path: str, body: bytes):
    """Return the request body as it may be stored in request logs, or None."""
    if path == "/api/auth" or path.startswith(NO_BODY_PREFIXES):
        return None
    text = body.decode("utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        return text[:5000]
    if isinstance(data, (dict, list)):
        text = json.dumps(redact_sensitive(data), ensure_ascii=False)
    return text[:5000]


class RequestLoggerMiddleware(BaseHTTPMiddleware):
    """Middleware to log all API requests to database"""
    
    # Endpoints to skip logging (to avoid noise)
    SKIP_ENDPOINTS = [
        "/api/status/",  # Task status polling
        "/static/",
        "/output/",
        "/.well-known/",
        "/favicon.ico"
    ]
    
    def __init__(self, app: ASGIApp):
        super().__init__(app)
    
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        # Skip certain endpoints
        path = request.url.path
        if any(path.startswith(skip) for skip in self.SKIP_ENDPOINTS):
            return await call_next(request)
        
        # Record start time
        start_time = time.time()
        
        # Get request info
        method = request.method
        ip_address = request.client.host if request.client else None
        user_agent = request.headers.get("user-agent", "")[:500]  # Limit length
        
        # Get user info from session cookie
        user_id = None
        email = None
        session_id = request.cookies.get("session_id")
        
        if session_id:
            try:
                from ..database.connection import SessionLocal
                from ..database import crud
                
                db = SessionLocal()
                try:
                    session = crud.get_session(db, session_id)
                    if session:
                        user_id = session.user_id
                        user = crud.get_user_by_id(db, session.user_id)
                        if user:
                            email = user.email
                finally:
                    db.close()
            except Exception:
                pass  # Don't fail request if logging fails
        
        # Get request body for POST/PUT requests (limited)
        request_body = None
        if method in ["POST", "PUT", "PATCH"]:
            try:
                body = await request.body()
                if body and len(body) < 10000:  # Limit to 10KB
                    request_body = sanitize_request_body(path, body)  # Redacted, limited size
            except Exception:
                pass
        
        # Process request
        response = await call_next(request)
        
        # Calculate duration
        duration_ms = int((time.time() - start_time) * 1000)
        
        # Log to database (async-safe)
        try:
            from ..database.connection import SessionLocal
            from ..database import crud
            
            db = SessionLocal()
            try:
                crud.log_request(
                    db=db,
                    endpoint=path,
                    method=method,
                    user_id=user_id,
                    email=email,
                    request_body=request_body,
                    response_status=response.status_code,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    duration_ms=duration_ms
                )
            finally:
                db.close()
        except Exception as e:
            # Don't fail request if logging fails
            print(f"Warning: Failed to log request: {e}")
        
        return response
