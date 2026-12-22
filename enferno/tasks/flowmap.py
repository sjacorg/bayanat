# -*- coding: utf-8 -*-
import json

from flask_login import current_user

from enferno.admin.models import Actor
from enferno.extensions import db
from enferno.tasks import celery
from enferno.utils.flowmap_utils import FlowmapUtils
from enferno.utils.search_utils import SearchUtils
from enferno.utils.visualization_jobs import finish_job


@celery.task
def generate_actor_flowmap(user_id: int, token: str, query_json: list) -> None:
    """
    Generate flowmap visualization data from actor life events.
    Stores {locations, flows, metadata} JSON for the user who asked.
    Query format: [{}] for all actors, or [{field: value}] for filtered.
    """

    def build() -> str:
        query = (
            SearchUtils(query_json, cls="actor")
            .get_query()
            .where(current_user.access_filter(Actor))
        )
        actors = db.session.execute(query).scalars().unique().all()
        return json.dumps(FlowmapUtils.generate_from_actors(actors))

    finish_job(user_id, token, build)
