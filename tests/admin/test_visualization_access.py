"""Maps, graphs and relation lists give a user only what they can open."""

import json
from unittest.mock import patch

import pytest
from flask import current_app
from sqlalchemy import inspect, select

from enferno.admin.models import Actor, ActorProfile, Atoa, AtoaInfo, Atob, Itoa, Itob
from enferno.extensions import db
from enferno.tasks.flowmap import generate_actor_flowmap
from enferno.tasks.graph import generate_graph
from enferno.user.models import User
from enferno.utils import visualization_jobs as jobs
from tests.factories import (  # noqa: F401
    ActorFactory,
    BulletinFactory,
    EventFactory,
    IncidentFactory,
    LocationFactory,
    restrict_to_roles,
)


@pytest.fixture(autouse=True)
def open_unless_restricted():
    with patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": False}):
        yield


@pytest.fixture
def actors(session, create_test_role, restrict_to_roles):  # noqa: F811
    """An open and a restricted actor, related, each with one event at a place of its own."""
    opened, secret = ActorFactory(), ActorFactory()
    places = [LocationFactory(), LocationFactory()]
    session.add_all([opened, secret, *places])
    session.commit()
    for actor, place in zip((opened, secret), places):
        event = EventFactory()
        event.location = place
        actor.events.append(event)
    kind = AtoaInfo(title="Kept private", reverse_title="Kept private")
    session.add(kind)
    session.commit()
    session.add(Atoa(actor_id=opened.id, related_actor_id=secret.id, related_as=kind.id))
    session.commit()
    restrict_to_roles(secret, ["TestRole"])
    return (opened.id, places[0].id), (secret.id, places[1].id)


def build(task, user, *args):
    token = "test"
    # A finished job closes the session, which the rest of the test still needs
    with patch.object(db.session, "remove"):
        task.run(user.id, token, *args)
    assert jobs.job_status(user.id, token) == "done"
    return json.loads(jobs.take_result(user.id, token))


def map_places(user, actor_ids):
    data = build(generate_actor_flowmap, user, [{"ids": actor_ids}])
    return {place["id"] for place in data["locations"]}


def places_in(graph):
    return {node["_id"] for node in graph["nodes"] if node["type"] == "Location"}


def test_map_leaves_out_actors_the_user_cannot_open(users, actors):
    admin, da_user, _, _ = users
    (opened, open_place), (secret, secret_place) = actors
    assert map_places(da_user, [opened, secret]) == {open_place}
    assert map_places(admin, [opened, secret]) == {open_place, secret_place}


def test_map_place_details_leave_out_actors_the_user_cannot_open(da_client, actors):
    (opened, open_place), (secret, secret_place) = actors
    response = da_client.post(
        "/admin/api/flowmap/actors-for-locations",
        json={"location_ids": [open_place, secret_place], "q": [{"ids": [opened, secret]}]},
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.json["data"]["items"]] == [opened]
    assert response.json["data"]["total"] == 1


def test_search_graph_leaves_out_what_belongs_to_a_restricted_actor(users, actors):
    admin, da_user, _, _ = users
    (opened, open_place), (secret, secret_place) = actors
    query = [{"ids": [opened, secret]}]
    graph = build(generate_graph, da_user, query, "actor")
    assert places_in(graph) == {open_place}
    masked = next(node for node in graph["nodes"] if node["id"] == f"Actor{secret}")
    assert (masked["title"], masked["restricted"]) == ("RESTRICTED", True)
    assert places_in(build(generate_graph, admin, query, "actor")) == {open_place, secret_place}
    # On its own it is not even confirmed as a match of the search
    assert build(generate_graph, da_user, [{"ids": [secret]}], "actor")["nodes"] == []


@pytest.mark.parametrize("expanded", ["true", "false"])
def test_record_graph_of_a_restricted_actor_is_one_masked_node(da_client, actors, expanded):
    secret = actors[1][0]
    params = {"id": secret, "type": "actor", "expanded": expanded}
    data = da_client.get("/admin/api/graph/json", query_string=params).json["data"]
    assert [node["title"] for node in data["nodes"]] == ["RESTRICTED"]
    assert data["links"] == []


def test_expanding_an_open_actor_stops_at_a_restricted_one(da_client, actors):
    (opened, open_place), _ = actors
    params = {"id": opened, "type": "actor", "expanded": "true"}
    data = da_client.get("/admin/api/graph/json", query_string=params).json["data"]
    assert places_in(data) == {open_place}
    assert "Kept private" not in json.dumps(data)


@pytest.mark.parametrize("kind", ["actor", "bulletin", "incident"])
def test_relations_of_a_restricted_record_are_refused(
    da_client, session, create_test_role, restrict_to_roles, kind  # noqa: F811
):
    records = {
        "actor": ActorFactory(),
        "bulletin": BulletinFactory(),
        "incident": IncidentFactory(),
    }
    session.add_all(records.values())
    session.commit()
    ids = {name: record.id for name, record in records.items()}
    session.add(Atob(actor_id=ids["actor"], bulletin_id=ids["bulletin"], comment="private"))
    session.add(Itoa(actor_id=ids["actor"], incident_id=ids["incident"], comment="private"))
    session.commit()
    other = "bulletin" if kind == "actor" else "actor"
    url = f"/admin/api/{kind}/relations/{ids[kind]}"

    allowed = da_client.get(url, query_string={"class": other})
    assert allowed.status_code == 200
    assert allowed.json["data"]["items"][0]["comment"] == "private"

    restrict_to_roles(session.get(type(records[kind]), ids[kind]), ["TestRole"])
    assert da_client.get(url, query_string={"class": other}).status_code == 403


@pytest.mark.parametrize("other", ["actor", "bulletin", "incident"])
def test_relation_to_a_restricted_record_is_masked_and_survives_a_save(
    da_client, users, session, create_test_role, restrict_to_roles, other  # noqa: F811
):
    opened = ActorFactory(id_number=[])
    secret = {"actor": ActorFactory, "bulletin": BulletinFactory, "incident": IncidentFactory}[
        other
    ]()
    session.add_all([opened, secret])
    session.commit()
    link = {
        "actor": lambda: Atoa(actor_id=opened.id, related_actor_id=secret.id, comment="private"),
        "bulletin": lambda: Atob(actor_id=opened.id, bulletin_id=secret.id, comment="private"),
        "incident": lambda: Itoa(actor_id=opened.id, incident_id=secret.id, comment="private"),
    }[other]()
    opened.assigned_to_id = users[1].id
    session.add_all([link, ActorProfile(actor_id=opened.id, mode=1)])
    session.commit()
    restrict_to_roles(secret, ["TestRole"])
    opened_id, secret_id = opened.id, secret.id
    model, link_key = type(link), inspect(link).identity

    url = f"/admin/api/actor/relations/{opened_id}"
    relations = da_client.get(url, query_string={"class": other}).json["data"]["items"]
    assert relations == [{other: {"id": secret_id, "restricted": True}, "restricted": True}]

    # The edit form sends the masked relation back; what it hides must not be lost
    url = f"/admin/api/actor/{opened_id}"
    item = da_client.get(url, query_string={"mode": "3"}).json["data"]
    item |= {f"{other}_relations": relations, "comments": "edited"}
    assert da_client.put(url, json={"item": item}).status_code == 200
    session.expire_all()
    assert session.get(Actor, opened_id).comments == "edited"
    assert session.get(model, link_key).comment == "private"


def test_incident_relation_to_a_restricted_bulletin_is_masked(
    da_client, session, create_test_role, restrict_to_roles  # noqa: F811
):
    incident, secret = IncidentFactory(), BulletinFactory()
    session.add_all([incident, secret])
    session.commit()
    session.add(Itob(incident_id=incident.id, bulletin_id=secret.id, comment="private"))
    session.commit()
    restrict_to_roles(secret, ["TestRole"])
    url, secret_id = f"/admin/api/incident/relations/{incident.id}", secret.id
    relations = da_client.get(url, query_string={"class": "bulletin"}).json["data"]["items"]
    assert relations == [{"bulletin": {"id": secret_id, "restricted": True}, "restricted": True}]


def test_graph_of_an_empty_search_is_empty(users):
    graph = build(generate_graph, users[0], [{"ids": [0]}], "actor")
    assert (graph["nodes"], graph["links"]) == ([], [])


@pytest.mark.parametrize("restrictive", [True, False])
def test_access_filter_agrees_with_can_access(roled_client, users, session, actors, restrictive):
    member = User.query.filter_by(username="TestUser").one()
    ids = [actor_id for actor_id, _ in actors]
    with patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": restrictive}):
        for user in (users[0], users[1], member):
            stmt = select(Actor).where(Actor.id.in_(ids))
            allowed = {a.id for a in session.scalars(stmt.where(user.access_filter(Actor)))}
            assert allowed == {a.id for a in session.scalars(stmt) if user.can_access(a)}


@pytest.mark.parametrize(
    "kind, task, body, params",
    [
        ("flowmap", "enferno.admin.views.flowmap.generate_actor_flowmap", {"q": [{}]}, {}),
        (
            "graph",
            "enferno.admin.views.activity.generate_graph",
            {"q": [{"tsv": "x"}]},
            {"type": "actor"},
        ),
    ],
)
def test_result_is_read_once_by_the_user_who_asked(da_client, users, kind, task, body, params):
    da_id, admin_id = users[1].id, users[0].id
    with patch(task) as queued:
        response = da_client.post(f"/admin/api/{kind}/visualize", json=body, query_string=params)
    token = response.json["data"]["task_id"]
    assert queued.delay.call_args.args[:2] == (da_id, token)

    def get(part, of=token):
        return da_client.get(f"/admin/api/{kind}/{part}", query_string={"id": of})

    assert get("status").json["data"]["status"] == "pending"
    jobs.finish_job(da_id, token, lambda: '{"nodes": []}')
    assert get("status").json["data"]["status"] == "done"
    assert get("data").json["data"] == {"nodes": []}
    assert get("data").status_code == 404

    jobs.finish_job(admin_id, "another", lambda: '{"nodes": []}')
    assert get("status", "another").status_code == 404
    assert get("data", "another").status_code == 404
    assert jobs.take_result(admin_id, "another")


def test_failed_job_says_so(users):
    user_id = users[0].id

    def fail():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError), patch.object(db.session, "remove"):
        jobs.finish_job(user_id, "failed", fail)
    assert jobs.job_status(user_id, "failed") == "error"
    assert jobs.take_result(user_id, "failed") is None
