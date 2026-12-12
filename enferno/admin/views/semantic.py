"""Search by meaning. Every route here lives under /api/ai/, behind the AI_ENABLED switch."""

from __future__ import annotations

import json
import time

from celery.exceptions import TimeoutError as WorkerTimeout
from flask import Response, request
from flask_security.decorators import current_user
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from enferno.admin.models import Activity, Bulletin
from enferno.extensions import db
from enferno.tasks import embed_query
from enferno.utils import embeddings
from enferno.utils.http_response import HTTPResponse

from . import admin
from .bulletins import list_item

WORKER_TIMEOUT = 10  # seconds a web request waits for the model worker
MAX_QUERY = 500  # characters
PAGE = 50


@admin.post("/api/ai/bulletins/search")
def api_ai_bulletin_search() -> Response:
    """Bulletins ranked by meaning and keyword match, in the shape of the bulletin list."""
    body = request.get_json(silent=True)
    query = str((body.get("q") if isinstance(body, dict) else None) or "").strip()[:MAX_QUERY]
    if not query:
        return HTTPResponse.error("Query text is required")
    started = time.monotonic()

    # The model lives in the worker on the `ai` queue, never in a web worker.
    result = embed_query.apply_async((query,), expires=WORKER_TIMEOUT)
    try:
        vector = result.get(timeout=WORKER_TIMEOUT)
    except WorkerTimeout:
        _log(query, started, error="worker timeout")
        return HTTPResponse.error("The AI worker did not answer", 503)
    finally:
        result.forget()

    hits = embeddings.search(query, vector)
    found = {
        b.id: b
        for b in db.session.scalars(
            select(Bulletin)
            .where(Bulletin.id.in_([i for i, _ in hits]))
            .options(
                selectinload(Bulletin.assigned_to),
                selectinload(Bulletin.first_peer_reviewer),
                selectinload(Bulletin.roles),
            )
        )
    }
    # Hits come from raw SQL: a record the user may not open is left out entirely.
    shown = [
        (i, keyword) for i, keyword in hits if i in found and current_user.can_access(found[i])
    ][:PAGE]
    # match tells the analyst why a record is listed: its words, or its meaning alone
    items = [
        {**list_item(found[i]), "match": "keyword" if keyword else "meaning"}
        for i, keyword in shown
    ]
    # meaning_only: results the keyword half did not match, what a keyword search would miss
    _log(
        query,
        started,
        results=len(items),
        meaning_only=sum(not keyword for _, keyword in shown),
    )
    return HTTPResponse.success(
        data={"items": items, "nextCursor": None, "total": len(items), "totalType": "exact"}
    )


def _log(query: str, started: float, **outcome) -> None:
    """One SEARCH activity per search by meaning: the query as a keyword search stores it,
    plus counts and timing in details. No record ids."""
    Activity.create(
        current_user,
        Activity.ACTION_SEARCH,
        Activity.STATUS_SUCCESS,
        [{"tsv": query}],
        "bulletin",
        details=json.dumps(
            {"mode": "meaning", "ms": round((time.monotonic() - started) * 1000), **outcome}
        ),
    )
