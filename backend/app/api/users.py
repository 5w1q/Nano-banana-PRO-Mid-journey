from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.models.job import Job, JobStatus
from app.models.user import User
from app.schemas.auth import UserOut
from app.workers.tasks import enqueue_process_job

router = APIRouter(prefix="/users", tags=["users"])


class QueueBody(BaseModel):
    paused: bool


@router.get("/me", response_model=UserOut)
def me(user: Annotated[User, Depends(get_current_user)]) -> User:
    return user


@router.patch("/me/queue", response_model=UserOut)
def set_queue_paused(
    body: QueueBody,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> User:
    if body.paused:
        user.queue_paused = True
        db.add(user)
        for job in (
            db.query(Job)
            .filter(Job.user_id == user.id, Job.status == JobStatus.queued)
            .all()
        ):
            job.status = JobStatus.paused
        db.commit()
        db.refresh(user)
        return user
    else:
        user.queue_paused = False
        paused_jobs = (
            db.query(Job)
            .filter(Job.user_id == user.id, Job.status == JobStatus.paused)
            .all()
        )
        for job in paused_jobs:
            job.status = JobStatus.queued
        db.add(user)
        db.commit()
        for job in paused_jobs:
            enqueue_process_job(job.id)
        db.refresh(user)
        return user
