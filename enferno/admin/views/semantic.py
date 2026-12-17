"""Search by meaning for bulletins and actors. Every route here lives under /api/ai/, behind the AI_ENABLED switch."""

from __future__ import annotations

import json
import time

from celery.exceptions import TimeoutError as WorkerTimeout
from flask import Response, current_app
from flask_security.decorators import current_user
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from enferno.admin.models import Activity, Actor, Bulletin
from enferno.admin.models.utils import can_view_media
from enferno.admin.validation.models import ActorQueryRequestModel, BulletinQueryRequestModel
from enferno.extensions import db
from enferno.tasks import embed_query
from enferno.utils import embeddings
from enferno.utils.http_response import HTTPResponse
from enferno.utils.logging_utils import get_logger
from enferno.utils.search_utils import SearchUtils
from enferno.utils.validation_utils import validate_with

from . import admin
from .actors import list_item as actor_list_item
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
    options = {
        # A user who may not see media must not find records through their document text
        "documents": can_view_media(),
        "only_documents": bool(validated_data.get("documents_only")),
    }
    return _search(validated_data, Bulletin, embeddings.search, list_item, options)


@admin.post("/api/ai/actors/search")
@validate_with(ActorQueryRequestModel)
def api_ai_actor_search(validated_data: dict) -> Response:
    """Actors ranked by meaning and keyword match, in the shape of the actor list."""
    return _search(validated_data, Actor, embeddings.search_actors, actor_list_item, {})


def _search(validated_data: dict, model, rank, list_item, options: dict) -> Response:
    """Run a search by meaning for the list of `model` records, ranked by `rank`."""
    entity = model.__tablename__
    blocks = validated_data.get("q") or [{}]
    query = str(blocks[0].get("tsv") or "").strip()[:MAX_QUERY]
    if not query:
        return HTTPResponse.error("Query text is required")
    started = time.monotonic()

    narrowed = SearchUtils(
        [{k: v for k, v in blocks[0].items() if k != "tsv"}, *blocks[1:]], entity
    ).get_query()
    filtered = narrowed.whereclause is not None
    ids = None
    if filtered:
        db.session.execute(text("SET LOCAL statement_timeout = 10000"))
        ids = db.session.scalars(
            narrowed.with_only_columns(model.id).limit(embeddings.FILTER_EXACT + 1)
        ).all()
        if not ids:
            _log(blocks, started, entity, results=0, meaning_only=0, filtered=True)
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
    if not filtered:
        hits = rank(query, vector, roles, open_access, **options)
    elif len(ids) <= embeddings.FILTER_EXACT:
        hits = rank(query, vector, roles, open_access, ids=ids, **options)
    else:
        # Too many records pass the filter to rank them all: take the widest ranking
        # and keep the hits that pass.
        hits = rank(query, vector, roles, open_access, k=embeddings.FILTER_WIDE, **options)
        passing = set(
            db.session.scalars(
                narrowed.with_only_columns(model.id).where(model.id.in_([i for i, _ in hits]))
            )
        )
        hits = [(i, match) for i, match in hits if i in passing]
    found = {
        r.id: r
        for r in db.session.scalars(
            select(model)
            .where(model.id.in_([i for i, _ in hits]))
            .options(
                selectinload(model.assigned_to),
                selectinload(model.first_peer_reviewer),
                selectinload(model.roles),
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
        entity,
        results=len(items),
        meaning_only=sum(match != "keyword" for _, match in shown),
        filtered=filtered,
    )
    return HTTPResponse.success(
        data={"items": items, "nextCursor": None, "total": len(items), "totalType": "exact"}
    )


def _log(blocks: list, started: float, entity: str, **outcome) -> None:
    """One SEARCH activity per search by meaning: the query as a keyword search stores it,
    plus counts and timing in details. No record ids."""
    Activity.create(
        current_user,
        Activity.ACTION_SEARCH,
        Activity.STATUS_SUCCESS,
        blocks,
        entity,
        details=json.dumps(
            {"mode": "meaning", "ms": round((time.monotonic() - started) * 1000), **outcome}
        ),
    )
