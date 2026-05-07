import io
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import get_current_user
from app.models.user import User
from app.services.images import read_dimensions
from app.services.rate_limit import check_user_minute
from app.services.storage import new_upload_key, put_stream

router = APIRouter(prefix="/uploads", tags=["uploads"])


class UploadOut(BaseModel):
    key: str
    width: int | None
    height: int | None
    mime: str


@router.post("", response_model=UploadOut)
async def upload_file(
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    file: UploadFile = File(...),
) -> UploadOut:
    _ = db
    check_user_minute("uploads", user.id, get_settings().rate_limit_uploads_per_minute_per_user)
    if not file.filename:
        raise HTTPException(400, "missing filename")
    key = new_upload_key(user.id, file.filename)
    data = await file.read()
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(400, "file too large (max 25MB)")
    mime = file.content_type or "application/octet-stream"
    try:
        w, h = read_dimensions(data)
    except Exception:
        w, h = None, None
    put_stream(key, io.BytesIO(data), mime, length=len(data))
    return UploadOut(key=key, width=w, height=h, mime=mime)
