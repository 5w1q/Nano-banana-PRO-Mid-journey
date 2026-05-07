from typing import Annotated

from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.db import get_db
from app.models.user import User
from app.security import decode_token

security = HTTPBearer(auto_error=False)


def _user_from_raw_jwt(db: Session, raw: str) -> User:
    sub = decode_token(raw)
    if sub is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    user = db.query(User).filter(User.email == sub).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user


def get_current_user(
    db: Annotated[Session, Depends(get_db)],
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> User:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return _user_from_raw_jwt(db, creds.credentials)


def get_current_user_bearer_or_query(
    db: Annotated[Session, Depends(get_db)],
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    token: str | None = Query(None, description="Same JWT as Authorization; for <img src>"),
) -> User:
    """Bearer header, or ?token= (img tags cannot send Authorization)."""
    raw = (token or "").strip()
    if not raw and creds is not None and creds.scheme.lower() == "bearer":
        raw = creds.credentials.strip()
    if not raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return _user_from_raw_jwt(db, raw)
