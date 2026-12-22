# -*- coding: utf-8 -*-
import json
from typing import Any

from flask_login import current_user

import enferno.utils.typing as t
from enferno.extensions import db
from enferno.tasks import celery
from enferno.utils.graph_utils import GraphUtils, class_mapping
from enferno.utils.search_utils import SearchUtils
from enferno.utils.visualization_jobs import finish_job


@celery.task
def generate_graph(user_id: t.id, token: str, query_json: Any, entity_type: str) -> None:
    """Generate the relations graph of a search and store it for the user who asked."""

    def build() -> str:
        graph_utils = GraphUtils(current_user)
        allowed = current_user.access_filter(class_mapping[entity_type])
        query = SearchUtils(query_json, cls=entity_type).get_query().where(allowed)
        result_set = db.session.execute(query)
        graph = None
        for item in result_set.scalars().unique().all():
            current_graph = graph_utils.get_graph_json(entity_type, item.id)
            graph = (
                current_graph if graph is None else graph_utils.merge_graphs(graph, current_graph)
            )
        empty = {"nodes": [], "links": [], "legend": graph_utils.get_legend()}
        return graph or json.dumps(empty)

    finish_job(user_id, token, build)
