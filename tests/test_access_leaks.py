"""Plant a secret in restricted records and look for it everywhere a limited user can read.

Every GET route is requested, so a new one is covered without touching this file. The
admin half proves that the secret really is there to be found.
"""

from unittest.mock import patch

import pytest
from flask import current_app, g

from enferno.admin.models import ActorProfile, Atoa, Atob, Btob, Itoa, Itob, Itoi, Media
from tests.factories import (  # noqa: F401
    ActorFactory,
    BulletinFactory,
    IncidentFactory,
    restrict_to_roles,
)

SECRET = "zqsecretzq"
KINDS = ("actor", "bulletin", "incident")
SKIPPED = ("static", "security.", "users.", "public.")  # no records, or they end the session
# Where the secret has to turn up for someone who may read it
RECORD_ROUTES = {
    f"admin.{route.format(kind)}"
    for kind in KINDS
    for route in ("api_{}_get", "{}_relations", "api_{}history")
}


@pytest.fixture
def planted(session, users, create_test_role, restrict_to_roles):  # noqa: F811
    """An open and a restricted record of each kind, every open one related to every restricted.

    Returns a value to try for each kind of route argument.
    """
    opened = [ActorFactory(name="Open"), BulletinFactory(title="Open"), IncidentFactory()]
    secret = [
        ActorFactory(name=SECRET),
        BulletinFactory(title=SECRET, description=SECRET),
        IncidentFactory(title=SECRET, description=SECRET),
    ]
    session.add_all(opened)
    session.commit()
    session.add_all(secret)
    session.commit()
    (a, b, i), (sa, sb, si) = ([r.id for r in records] for records in (opened, secret))
    medias = [
        Media(title=SECRET, media_file=f"{SECRET}-{n}.pdf", media_file_type="pdf", etag=n, **owner)
        for n, owner in (
            ("1", {"actor_id": a}),
            ("2", {"actor_id": sa}),
            ("3", {"bulletin_id": sb}),
        )
    ]
    profiles = [ActorProfile(actor_id=a, mode=1), ActorProfile(actor_id=sa, description=SECRET)]
    session.add_all(
        [
            *medias,
            *profiles,
            Atoa(actor_id=a, related_actor_id=sa, comment=SECRET),
            Atob(actor_id=a, bulletin_id=sb, comment=SECRET),
            Itoa(actor_id=a, incident_id=si, comment=SECRET),
            Atob(actor_id=sa, bulletin_id=b, comment=SECRET),
            Btob(bulletin_id=b, related_bulletin_id=sb, comment=SECRET),
            Itob(incident_id=si, bulletin_id=b, comment=SECRET),
            Itoa(actor_id=sa, incident_id=i, comment=SECRET),
            Itob(incident_id=i, bulletin_id=sb, comment=SECRET),
            Itoi(incident_id=i, related_incident_id=si, comment=SECRET),
        ]
    )
    session.commit()
    for record in [*opened, *secret]:
        session.refresh(record)
        record.create_revision(user_id=users[0].id)
    for record in secret:
        restrict_to_roles(record, ["TestRole"])
    ids = sorted({r.id for r in [*opened, *secret, *medias, *profiles]})
    with patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": False}):
        yield ids, [media.media_file for media in medias]


def read_everything(client, planted):
    """Return the routes that answered, and those whose answer holds the secret."""
    ids, files = planted
    answered, leaks = set(), set()

    def look(name, response):
        # The tests share one app context, which would keep a user of a closed session
        g.pop("_login_user", None)
        if response.status_code == 200:
            answered.add(name)
        if SECRET in response.get_data(as_text=True):
            leaks.add(name)

    for rule in current_app.url_map.iter_rules():
        if "GET" not in rule.methods or any(part in rule.endpoint for part in SKIPPED):
            continue
        by_name = any("Unicode" in type(c).__name__ for c in rule._converters.values())
        for value in files if by_name else ids:
            _, url = rule.build(dict.fromkeys(rule._converters, value) | (rule.defaults or {}))
            for kind in KINDS:
                query = {"class": kind, "type": kind, "id": value}
                look(rule.endpoint, client.get(url, query_string=query))
    for kind in KINDS:
        body = {"q": {} if kind == "incident" else [{}], "per_page": 100}
        look(f"{kind} list", client.post(f"/admin/api/{kind}s/", json=body))
    return answered, leaks


def test_a_limited_user_never_reads_a_restricted_record(da_client, planted):
    answered, leaks = read_everything(da_client, planted)
    assert leaks == set()
    assert RECORD_ROUTES | {f"{kind} list" for kind in KINDS} <= answered


def test_the_secret_is_there_to_be_found(admin_client, planted):
    _, leaks = read_everything(admin_client, planted)
    assert RECORD_ROUTES | {f"{kind} list" for kind in KINDS} | {"admin.api_media_get"} <= leaks
