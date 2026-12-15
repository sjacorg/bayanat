"""Search by meaning. Every route here lives under /api/ai/, behind the AI_ENABLED switch."""

from __future__ import annotations

import json
import time

from celery.exceptions import TimeoutError as WorkerTimeout
from flask import Response, current_app
from flask_security.decorators import current_user
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from enferno.admin.models import Activity, Bulletin
from enferno.admin.models.utils import can_view_media
from enferno.admin.validation.models import BulletinQueryRequestModel
from enferno.extensions import db
from enferno.tasks import embed_query
from enferno.utils import embeddings
from enferno.utils.http_response import HTTPResponse
from enferno.utils.logging_utils import get_logger
from enferno.utils.search_utils import SearchUtils
from enferno.utils.validation_utils import validate_with

from . import admin
from .bulletins import list_item

logger = get_logger()

WORKER_TIMEOUT = 10  # seconds a web request waits for the model worker
MAX_QUERY = 500  # characters
PAGE = 50


class SearchRequestModel(BulletinQueryRequestModel):
    documents_only: bool = False  # rank by the text of documents alone


@admin.post("/api/ai/bulletins/search")
@validate_with(SearchRequestModel)
def api_ai_bulletin_search(validated_data: dict) -> Response:
    """Bulletins ranked by meaning and keyword match, in the shape of the bulletin list.

    Takes the bulletin list's own query. The text of its first block is what gets ranked;
    every other field narrows the records that are ranked.
    """
    blocks = validated_data.get("q") or [{}]
    query = str(blocks[0].get("tsv") or "").strip()[:MAX_QUERY]
    if not query:
        return HTTPResponse.error("Query text is required")
    started = time.monotonic()

    narrowed = SearchUtils(
        [{k: v for k, v in blocks[0].items() if k != "tsv"}, *blocks[1:]], "bulletin"
    ).get_query()
    filtered = narrowed.whereclause is not None
    ids = None
    if filtered:
        db.session.execute(text("SET LOCAL statement_timeout = 10000"))
        ids = db.session.scalars(
            narrowed.with_only_columns(Bulletin.id).limit(embeddings.FILTER_EXACT + 1)
        ).all()
        if not ids:
            _log(blocks, started, results=0, meaning_only=0, filtered=True)
            return HTTPResponse.success(
                data={"items": [], "nextCursor": None, "total": 0, "totalType": "exact"}
            )

    # The model lives in the worker on the `ai` queue, never in a web worker.
    result = embed_query.apply_async((query,), expires=WORKER_TIMEOUT)
    try:
        vector = result.get(timeout=WORKER_TIMEOUT)
    except WorkerTimeout:
        # Not written to the activity log: that records searches that ran
        logger.warning("AI search: the worker on the ai queue did not answer in time")
        return HTTPResponse.error("The AI worker did not answer", 503)
    finally:
        result.forget()

    roles = None if current_user.has_role("Admin") else [r.id for r in current_user.roles]
    open_access = not current_app.config.get("ACCESS_CONTROL_RESTRICTIVE")
    # A user who may not see media must not find records through their document text
    documents = can_view_media()
    scope = {"documents": documents, "only_documents": bool(validated_data.get("documents_only"))}
    if not filtered:
        hits = embeddings.search(query, vector, roles, open_access, **scope)
    elif len(ids) <= embeddings.FILTER_EXACT:
        hits = embeddings.search(query, vector, roles, open_access, ids=ids, **scope)
    else:
        # Too many records pass the filter to rank them all: take the widest ranking
        # and keep the hits that pass.
        hits = embeddings.search(
            query, vector, roles, open_access, k=embeddings.FILTER_WIDE, **scope
        )
        passing = set(
            db.session.scalars(
                narrowed.with_only_columns(Bulletin.id).where(Bulletin.id.in_([i for i, _ in hits]))
            )
        )
        hits = [(i, match) for i, match in hits if i in passing]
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
    shown = [(i, match) for i, match in hits if i in found and current_user.can_access(found[i])][
        :PAGE
    ]
    # match tells the analyst why a record is listed: its words, its meaning, or the
    # text of one of its documents
    items = [{**list_item(found[i]), "match": match} for i, match in shown]
    # meaning_only: results the keyword half did not match, what a keyword search would miss
    _log(
        blocks,
        started,
        results=len(items),
        meaning_only=sum(match != "keyword" for _, match in shown),
        filtered=filtered,
    )
    return HTTPResponse.success(
        data={"items": items, "nextCursor": None, "total": len(items), "totalType": "exact"}
    )


def _log(blocks: list, started: float, **outcome) -> None:
    """One SEARCH activity per search by meaning: the query as a keyword search stores it,
    plus counts and timing in details. No record ids."""
    Activity.create(
        current_user,
        Activity.ACTION_SEARCH,
        Activity.STATUS_SUCCESS,
        blocks,
        "bulletin",
        details=json.dumps(
            {"mode": "meaning", "ms": round((time.monotonic() - started) * 1000), **outcome}
        ),
    )
