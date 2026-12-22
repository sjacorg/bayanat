# -*- coding: utf-8 -*-
"""Hand a map or graph built by a Celery task to the request that asked for it.

Every request builds its own result, stored under its own token for the user who
asked and deleted when it is read, or after RESULT_TTL. Nothing is reused, so a
result follows what the user could open when it was built.
"""

import secrets
from typing import Callable

from enferno.extensions import db, rds
from enferno.user.models import User
from enferno.utils.acting_as import acting_as

PENDING_TTL = 60 * 60  # the longest a job may wait and run
RESULT_TTL = 5 * 60  # the longest a result waits to be read


def _key(user_id: int, token: str, part: str) -> str:
    return f"visualization:{user_id}:{token}:{part}"


def start_job(task, user_id: int, *args) -> str:
    """Queue `task(user_id, token, *args)` and return the token to poll with."""
    token = secrets.token_urlsafe(16)
    # Set before the task is queued, so the first status check finds it
    rds.set(_key(user_id, token, "status"), "pending", ex=PENDING_TTL)
    task.delay(user_id, token, *args)
    return token


def finish_job(user_id: int, token: str, build: Callable[[], str]) -> None:
    """Build the result as the user who asked, and store it or that it failed."""
    try:
        with acting_as(db.session.get(User, user_id)):
            result = build()
        rds.set(_key(user_id, token, "data"), result, ex=RESULT_TTL)
    except Exception:
        rds.set(_key(user_id, token, "status"), "error", ex=RESULT_TTL)
        raise  # Celery logs it
    rds.set(_key(user_id, token, "status"), "done", ex=RESULT_TTL)


def job_status(user_id: int, token: str) -> str | None:
    status = rds.get(_key(user_id, token, "status"))
    return status.decode() if status else None


def take_result(user_id: int, token: str) -> bytes | None:
    """Return the stored result and delete it."""
    return rds.getdel(_key(user_id, token, "data"))
