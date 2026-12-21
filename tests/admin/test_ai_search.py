"""Search by meaning: the AI_ENABLED switch, access roles on every hit, and embedding upkeep."""

from types import SimpleNamespace
from unittest.mock import patch

import uuid
import json
import os

import pytest
from celery.exceptions import TimeoutError as WorkerTimeout
from flask import current_app
from sqlalchemy import text

from enferno.utils import embeddings
from tests.factories import (  # noqa: F401
    ActorFactory,
    ActorProfileFactory,
    BulletinFactory,
    restrict_to_roles,
)

SEARCH = "/admin/api/ai/bulletins/search"


def fake_vector(seed: float = 1.0) -> list[float]:
    return [seed] + [0.0] * (embeddings.DIMENSIONS - 1)


def worker_answers(vector):
    """Stand in for the model worker on the `ai` queue."""
    return patch(
        "enferno.admin.views.semantic.embed_query.apply_async",
        return_value=SimpleNamespace(get=lambda timeout: vector, forget=lambda: None),
    )


def test_ai_routes_404_when_disabled(app, admin_client):
    for rule in app.url_map.iter_rules():
        if app.view_functions[rule.endpoint].__module__.endswith(".semantic"):
            assert "/api/ai/" in rule.rule, f"{rule.rule} escapes the AI_ENABLED switch"
    with patch.dict(current_app.config, {"AI_ENABLED": False}):
        assert admin_client.post(SEARCH, json={"q": [{"tsv": "x"}]}).status_code == 404


@pytest.mark.parametrize("page", ["/admin/bulletins/", "/admin/actors/"])
@pytest.mark.parametrize("enabled", [True, False])
def test_search_toggle_shows_only_when_enabled(admin_client, enabled, page):
    with patch.dict(current_app.config, {"AI_ENABLED": enabled}):
        page = admin_client.get(page).data
    assert (b'@click="setByMeaning(true)"' in page) is enabled


def test_search_leaves_out_records_the_user_cannot_open(
    da_client, session, create_test_role, restrict_to_roles  # noqa: F811
):
    visible, secret = BulletinFactory(), BulletinFactory()
    session.add_all([visible, secret])
    session.commit()
    restrict_to_roles(secret, ["TestRole"])
    visible_id, secret_id = visible.id, secret.id  # the request detaches both

    with (
        patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": False}),
        worker_answers(fake_vector()),
        patch(
            "enferno.utils.embeddings.search",
            return_value=[(secret_id, "keyword"), (visible_id, "meaning")],
        ),
    ):
        response = da_client.post(SEARCH, json={"q": [{"tsv": "detention"}]})
    assert response.status_code == 200
    items = response.json["data"]["items"]
    assert [(item["id"], item["match"]) for item in items] == [(visible_id, "meaning")]

    from enferno.admin.models import Activity

    activity = session.query(Activity).order_by(Activity.id.desc()).first()
    details = json.loads(activity.details)
    assert (activity.action, activity.subject) == ("SEARCH", [{"tsv": "detention"}])
    assert (details["mode"], details["results"], details["meaning_only"]) == ("meaning", 1, 1)


@pytest.mark.parametrize("only", [False, True])
@pytest.mark.parametrize("client, documents", [("admin_client", True), ("da_client", False)])
def test_document_text_is_searched_only_for_users_who_may_see_media(
    request, client, documents, only
):
    with (
        worker_answers(fake_vector()),
        patch("enferno.utils.embeddings.search", return_value=[]) as search,
    ):
        body = {"q": [{"tsv": "detention"}], "documents_only": only}
        assert request.getfixturevalue(client).post(SEARCH, json=body).status_code == 200
    assert search.call_args.kwargs == {"documents": documents, "only_documents": only}


def test_search_answers_503_when_the_worker_is_silent(admin_client):
    def silent(timeout):
        raise WorkerTimeout()

    silent_result = SimpleNamespace(get=silent, forget=lambda: None)
    with patch("enferno.admin.views.semantic.embed_query.apply_async", return_value=silent_result):
        assert admin_client.post(SEARCH, json={"q": [{"tsv": "detention"}]}).status_code == 503


def test_search_needs_query_text(admin_client):
    assert admin_client.post(SEARCH, json={"q": [{"tsv": "  "}]}).status_code == 400


def test_bulletin_text_is_titles_then_clean_description():
    row = SimpleNamespace(
        title="Raid", title_ar="Raid", description="<p>Soldiers&nbsp;entered &amp; searched</p>"
    )
    assert embeddings.bulletin_text(row) == "Raid\nSoldiers entered & searched"


@pytest.fixture
def embedding_table(session):
    """The pgvector table, rolled back with the test. Skipped where pgvector is not installed."""
    available = session.execute(
        text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    ).scalar()
    if not available:
        if os.environ.get("CI"):
            pytest.fail(
                "pgvector is missing from the CI database: the AI search tests would not run"
            )
        pytest.skip("pgvector is not installed on this Postgres server")
    session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    embeddings.setup()
    yield
    session.rollback()
    session.execute(
        text("DROP TABLE IF EXISTS bulletin_embedding, document_embedding, actor_embedding")
    )
    session.execute(text("DROP EXTENSION IF EXISTS vector"))
    session.commit()


def test_embed_step_embeds_only_new_and_changed_bulletins(session, embedding_table):
    first, second = BulletinFactory(), BulletinFactory()
    session.add_all([first, second])
    session.commit()
    start = min(first.id, second.id) - 1

    def run_pass() -> list[str]:
        embedded = []

        def fake_embed(texts):
            embedded.extend(texts)
            return [fake_vector() for _ in texts]

        with patch("enferno.utils.embeddings.embed", side_effect=fake_embed):
            after = start
            while after is not None:
                after = embeddings.embed_step(after)
        return embedded

    assert len(run_pass()) == 2
    assert run_pass() == []  # nothing changed, nothing embedded

    first.status = "Updated"  # not part of the embedded text
    second.title = "A new title"
    session.commit()
    assert [t.splitlines()[0] for t in run_pass()] == ["A new title"]

    # every vector is equal here, so only the keyword half can rank: its match comes first
    hits = embeddings.search("new title", fake_vector())
    assert hits[0] == (second.id, "keyword")
    assert (first.id, "meaning") in hits


def test_search_ranks_only_records_the_roles_can_open(
    session, embedding_table, create_test_role, restrict_to_roles  # noqa: F811
):
    opened, restricted = BulletinFactory(), BulletinFactory()
    session.add_all([opened, restricted])
    session.commit()
    restrict_to_roles(restricted, ["TestRole"])
    role_id = restricted.roles[0].id
    with patch("enferno.utils.embeddings.embed", side_effect=lambda t: [fake_vector()] * len(t)):
        after = min(opened.id, restricted.id) - 1
        while after is not None:
            after = embeddings.embed_step(after)

    def ids(roles, open_access=True):
        found = {i for i, _ in embeddings.search("anything", fake_vector(), roles, open_access)}
        return found & {opened.id, restricted.id}

    assert ids(None) == {opened.id, restricted.id}  # may open every record
    assert ids([]) == {opened.id}
    assert ids([role_id]) == {opened.id, restricted.id}
    assert ids([], open_access=False) == set()
    assert ids([role_id], open_access=False) == {restricted.id}


@pytest.mark.parametrize("exact_limit", [embeddings.FILTER_EXACT, 0])
@pytest.mark.parametrize("keep", ["both", "one", "none"])
def test_search_ranks_within_the_other_filters(
    admin_client, session, embedding_table, exact_limit, keep
):
    """Filters narrow the ranked records, both when few pass (exact) and when many do (wide)."""
    wanted, other = BulletinFactory(), BulletinFactory()
    session.add_all([wanted, other])
    session.commit()
    wanted_id, other_id = wanted.id, other.id  # the request detaches both
    with patch("enferno.utils.embeddings.embed", side_effect=lambda t: [fake_vector()] * len(t)):
        after = min(wanted_id, other_id) - 1
        while after is not None:
            after = embeddings.embed_step(after)

    block = {"both": {}, "one": {"ids": [wanted_id]}, "none": {"ids": [0]}}[keep]
    expected = {"both": {wanted_id, other_id}, "one": {wanted_id}, "none": set()}[keep]
    with worker_answers(fake_vector()), patch.object(embeddings, "FILTER_EXACT", exact_limit):
        response = admin_client.post(SEARCH, json={"q": [{"tsv": "anything", **block}]})
    assert response.status_code == 200
    found = {item["id"] for item in response.json["data"]["items"]}
    assert found & {wanted_id, other_id} == expected


def test_embedding_lock_belongs_to_its_pass(app):
    """A pass that outlived its lock can neither renew nor release the next pass's lock."""
    from enferno.extensions import rds
    from enferno.utils import embeddings

    rds.delete(embeddings.LOCK)
    stalled = embeddings.acquire_lock()
    assert stalled and embeddings.acquire_lock() is None
    rds.delete(embeddings.LOCK)  # the stalled pass's lock expired
    current = embeddings.acquire_lock()
    assert not embeddings.renew_lock(stalled)
    embeddings.release_lock(stalled)
    assert embeddings.renew_lock(current)
    embeddings.release_lock(current)
    assert embeddings.acquire_lock()
    rds.delete(embeddings.LOCK)


@pytest.mark.parametrize("answers", [True, False])
def test_ai_check_fails_when_the_worker_is_silent(app, answers):
    from enferno.commands import ai_check

    def get(timeout):
        if not answers:
            raise WorkerTimeout()
        return [0.0] * embeddings.DIMENSIONS

    result = SimpleNamespace(get=get, forget=lambda: None)
    with patch("enferno.tasks.embed_query.apply_async", return_value=result):
        outcome = app.test_cli_runner().invoke(ai_check)
    assert (outcome.exit_code == 0) is answers


def test_ai_status_says_when_the_table_is_missing(app, session):
    from enferno.commands import ai_status

    outcome = app.test_cli_runner().invoke(ai_status)
    assert outcome.exit_code == 1 and "does not exist" in outcome.output


def test_ai_status_reports_progress(app, embedding_table):
    from enferno.commands import ai_status

    outcome = app.test_cli_runner().invoke(ai_status)
    assert outcome.exit_code == 0 and "bulletins embedded" in outcome.output
    assert "documents embedded" in outcome.output
    assert "actors embedded" in outcome.output


def word_spans(document: str) -> list[tuple[int, int]]:
    """Stand in for the model's tokenizer: one token per word."""
    import re

    return [m.span() for m in re.finditer(r"\S+", document)]


def test_document_pieces_overlap_and_cover_the_text():
    words = [f"w{n}" for n in range(1000)]
    with patch("enferno.utils.embeddings._token_spans", side_effect=word_spans):
        assert embeddings.document_pieces("short text here") == ["short text here"]
        assert embeddings.document_pieces("   ") == []
        pieces = embeddings.document_pieces(" ".join(words))
    step = embeddings.PIECE_TOKENS - embeddings.PIECE_OVERLAP
    assert [p.split()[0] for p in pieces] == [f"w{n}" for n in range(0, 1000 - 32, step)]
    assert all(len(p.split()) <= embeddings.PIECE_TOKENS for p in pieces)
    assert pieces[-1].split()[-1] == "w999"
    # neighbours share the overlap
    assert pieces[0].split()[-embeddings.PIECE_OVERLAP :] == pieces[1].split()[:32]


def test_embed_documents_step_follows_the_ocr_text(session, embedding_table):
    from enferno.admin.models import Extraction, Media

    bulletin = BulletinFactory()
    session.add(bulletin)
    session.commit()

    def document(words: int, status: str = "processed") -> Extraction:
        media = Media(
            media_file=f"{words}-{status}.pdf",
            media_file_type="application/pdf",
            etag=f"{words}-{status}",
            bulletin_id=bulletin.id,
        )
        session.add(media)
        session.flush()
        row = Extraction(
            media_id=media.id,
            status=status,
            word_count=words,
            history=[],
            text=" ".join(f"w{n}" for n in range(words)),
        )
        session.add(row)
        session.commit()
        return row

    short, long, noise, unreadable = (
        document(30),
        document(3000),
        document(2),
        document(40, status="cant_read"),
    )
    start = short.id - 1

    def run_pass() -> int:
        embedded = []

        def fake_embed(texts):
            assert len(texts) <= embeddings.DOCUMENT_BUDGET
            embedded.extend(texts)
            return [fake_vector() for _ in texts]

        with (
            patch("enferno.utils.embeddings.embed", side_effect=fake_embed),
            patch("enferno.utils.embeddings._token_spans", side_effect=word_spans),
        ):
            after = start
            while after is not None:
                after = embeddings.embed_documents_step(after)
        return len(embedded)

    def stored() -> dict:
        rows = session.execute(
            text(
                "SELECT extraction_id, count(*), min(pieces) FROM document_embedding "
                "GROUP BY extraction_id"
            )
        )
        return {r[0]: (r[1], r[2]) for r in rows}

    with patch("enferno.utils.embeddings.MAX_PIECES", 2):
        assert run_pass() == 3  # the short one, and the first two pieces of the long one
        assert stored() == {short.id: (1, 1), long.id: (2, 7)}
        assert run_pass() == 0  # nothing changed, nothing embedded
    # a higher cap adds the missing pieces and embeds nothing twice
    assert run_pass() == 5
    assert stored()[long.id] == (7, 7)

    short.text = "a corrected reading of the same page"
    short.word_count = 7
    long.status = "cant_read"  # marked unreadable: it leaves the search
    session.commit()
    assert run_pass() == 1
    assert stored() == {short.id: (1, 1)}
    assert noise.id not in stored() and unreadable.id not in stored()

    # pieces cut another way replace the old ones, never mix with them
    with patch("enferno.utils.embeddings.DOCUMENT_VERSION", "other"):
        assert run_pass() == 1
    # text the model reads nothing in, or no text at all, leaves no embedding and stops no pass
    short.text = "         "
    unreadable.status, unreadable.text = "processed", None
    session.commit()
    with patch("enferno.utils.embeddings.DOCUMENT_VERSION", "other"):
        assert run_pass() == 0
    assert stored() == {}


def test_document_pass_has_its_own_lock(app):
    from enferno.extensions import rds

    rds.delete(embeddings.LOCK, embeddings.DOCUMENT_LOCK)
    bulletins = embeddings.acquire_lock()
    documents = embeddings.acquire_lock(embeddings.DOCUMENT_LOCK)
    assert bulletins and documents
    assert embeddings.acquire_lock(embeddings.DOCUMENT_LOCK) is None
    assert not embeddings.renew_lock(bulletins, embeddings.DOCUMENT_LOCK)
    embeddings.release_lock(documents, embeddings.DOCUMENT_LOCK)
    assert embeddings.renew_lock(bulletins)
    rds.delete(embeddings.LOCK, embeddings.DOCUMENT_LOCK)


def test_search_finds_a_bulletin_by_the_text_of_its_document(
    session, embedding_table, create_test_role, restrict_to_roles  # noqa: F811
):
    from enferno.admin.models import Extraction, Media

    scanned, plain = BulletinFactory(), BulletinFactory()
    session.add_all([scanned, plain])
    session.commit()
    media = Media(
        media_file="scan.pdf",
        media_file_type="application/pdf",
        etag="scan",
        bulletin_id=scanned.id,
    )
    session.add(media)
    session.flush()
    # long enough for several pieces: the bulletin must still be listed once
    words = " ".join(f"w{n}" for n in range(1500))
    row = Extraction(media_id=media.id, status="processed", word_count=1500, history=[], text=words)
    session.add(row)
    session.commit()
    with (
        patch("enferno.utils.embeddings.embed", side_effect=lambda t: [fake_vector()] * len(t)),
        patch("enferno.utils.embeddings._token_spans", side_effect=word_spans),
    ):
        after = row.id - 1
        while after is not None:
            after = embeddings.embed_documents_step(after)

    # neither bulletin is embedded itself and no word matches: only the document can list one
    def hits(*args, **kwargs):
        return [h for h in embeddings.search("zzzz", fake_vector(), *args, **kwargs)]

    assert hits() == [(scanned.id, "document")]
    assert hits(ids=[scanned.id, plain.id]) == [(scanned.id, "document")]
    assert hits(ids=[plain.id]) == []
    assert hits(documents=False) == []  # a user who may not see media
    assert hits(documents=False, only_documents=True) == []
    assert hits(only_documents=True) == [(scanned.id, "document")]

    restrict_to_roles(scanned, ["TestRole"])
    assert hits([]) == []
    assert hits([scanned.roles[0].id]) == [(scanned.id, "document")]

    row.status = "cant_read"  # no longer readable: not searched, even before the pass removes it
    session.commit()
    assert hits() == []
    row.status = "processed"
    session.commit()

    # without its index the documents are not searched
    session.execute(text("DROP INDEX ix_document_embedding_hnsw"))
    assert hits() == []


def test_documents_do_not_outrank_a_word_match_or_crowd_out_other_records(session, embedding_table):
    from enferno.admin.models import Extraction, Media

    near = fake_vector()
    closer = [0.8, 0.6] + [0.0] * (embeddings.DIMENSIONS - 2)
    far = [0.6, 0.8] + [0.0] * (embeddings.DIMENSIONS - 2)
    named, scanned, filed = (
        BulletinFactory(title="zzqx"),
        BulletinFactory(title="other"),
        BulletinFactory(title="filed"),
    )
    session.add_all([named, scanned, filed])
    session.commit()
    first = None
    for bulletin, words in ((scanned, 1500), (filed, 30)):
        media = Media(
            media_file=f"{words}.pdf",
            media_file_type="application/pdf",
            etag=str(words),
            bulletin_id=bulletin.id,
        )
        session.add(media)
        session.flush()
        row = Extraction(
            media_id=media.id,
            status="processed",
            word_count=words,
            history=[],
            text=" ".join(f"w{n}" for n in range(words)),
        )
        session.add(row)
        session.commit()
        first = first or row.id

    # the scanned record is nearest, by its own text and by its long document; the named
    # record's own text is closer than the filed record's document
    def fake_embed(texts):
        import re

        def long_document(t):  # a bulletin's own random description is not one
            return re.fullmatch(r"(w\d+ ?)+", t) and len(t.split()) > 30

        return [
            (
                near
                if t.startswith("other") or long_document(t)
                else closer if t.startswith("zzqx") else far
            )
            for t in texts
        ]

    with (
        patch("enferno.utils.embeddings.embed", side_effect=fake_embed),
        patch("enferno.utils.embeddings._token_spans", side_effect=word_spans),
    ):
        after = min(named.id, scanned.id, filed.id) - 1
        while after is not None:
            after = embeddings.embed_step(after)
        after = first - 1
        while after is not None:
            after = embeddings.embed_documents_step(after)
    # the filed record can only be found through its document
    session.execute(
        text("DELETE FROM bulletin_embedding WHERE bulletin_id = :id"), {"id": filed.id}
    )

    # near by its own text and by its document is still one vote: the word match stays on top
    assert [i for i, _ in embeddings.search("zzqx", near)][:2] == [named.id, scanned.id]
    # a document lists its record below records whose own text is closer
    assert embeddings.search("qqzzvv", near)[:3] == [
        (scanned.id, "meaning"),
        (named.id, "meaning"),
        (filed.id, "document"),
    ]
    # documents alone: no word match, no record's own text
    assert embeddings.search("zzqx", near, only_documents=True) == [
        (scanned.id, "document"),
        (filed.id, "document"),
    ]
    # the several pieces of the long document do not push the other listed record out
    listed = embeddings.search("qqzzvv", near, ids=[scanned.id, filed.id], k=2)
    assert dict(listed) == {scanned.id: "meaning", filed.id: "document"}


def test_word_match_uses_the_raw_text_only_for_latin_words():
    assert embeddings._word_match("Soldiers", "t0") == "search ILIKE :t0"
    for term in ("اعتقال", "2012", "a1"):
        assert embeddings._word_match(term, "t0") == "normalize_arabic_text(search) ILIKE :t0"


def test_word_match_finds_every_record_with_the_words(session, embedding_table):
    """Latin words match regardless of case, Arabic ones across letter variants, and a word
    in a long description ranks below one in the title without being dropped."""
    in_body = BulletinFactory(title="Report", description="Soldiers raided the إدارة office")
    in_title = BulletinFactory(title="Soldiers at the ادارة", description="Short")
    other = BulletinFactory(title="Unrelated", description="Nothing here")
    session.add_all([in_body, in_title, other])
    session.commit()
    with patch("enferno.utils.embeddings.embed", side_effect=lambda t: [fake_vector()] * len(t)):
        after = min(b.id for b in (in_body, in_title, other)) - 1
        while after is not None:
            after = embeddings.embed_step(after)

    hits = embeddings.search("SOLDIERS ادارة", fake_vector())
    keyword = [i for i, match in hits if match == "keyword"]
    assert keyword == [in_title.id, in_body.id]
    assert other.id not in keyword


# Actors

ACTOR_SEARCH = "/admin/api/ai/actors/search"


def embed_all_actors(*actors) -> list[str]:
    """Run the actor pass over these actors; return the texts it embedded."""
    embedded = []

    def fake_embed(texts):
        embedded.extend(texts)
        return [fake_vector() for _ in texts]

    with patch("enferno.utils.embeddings.embed", side_effect=fake_embed):
        after = min(a.id for a in actors) - 1
        while after is not None:
            after = embeddings.embed_step(after, actors=True)
    return embedded


def test_actor_text_is_names_then_clean_profile_descriptions():
    row = SimpleNamespace(
        name="Sami", name_ar="سامي", descriptions="<p>Detained&nbsp;in 2012</p>\x1eReleased"
    )
    assert embeddings.actor_text(row) == "Sami\nسامي\nDetained in 2012\nReleased"
    assert embeddings.actor_text(SimpleNamespace(name=" ", name_ar=None, descriptions=None)) == ""


def test_actor_pass_follows_names_and_profiles(session, embedding_table):
    actor, other = ActorFactory(name="First Name"), ActorFactory()
    profile = ActorProfileFactory(description="Seen at the checkpoint")
    profile.actor = actor
    session.add_all([actor, other, profile])
    session.commit()

    texts = embed_all_actors(actor, other)
    assert len(texts) == 2 and "Seen at the checkpoint" in texts[0]
    assert embed_all_actors(actor, other) == []  # nothing changed, nothing embedded

    actor.occupation = "Teacher"  # not part of the embedded text
    session.commit()
    assert embed_all_actors(actor, other) == []
    profile.description = "Moved to another city"
    session.commit()
    assert [t.splitlines()[-1] for t in embed_all_actors(actor, other)] == ["Moved to another city"]

    profile.deleted = True  # a deleted profile no longer describes the actor
    session.commit()
    assert "Moved to another city" not in embed_all_actors(actor, other)[0]

    hits = embeddings.search_actors("first name", fake_vector())
    assert hits[0] == (actor.id, "keyword")
    assert (other.id, "meaning") in hits

    session.delete(other)  # the embedding goes with the actor
    session.commit()
    assert not session.execute(
        text("SELECT 1 FROM actor_embedding WHERE actor_id = :id"), {"id": other.id}
    ).scalar()


def test_actor_that_lost_its_text_is_no_longer_found_by_it(session, embedding_table):
    actor = ActorFactory(name="", name_ar=None, comments="")
    profile = ActorProfileFactory(description="Seen at the checkpoint")
    profile.actor = actor
    session.add_all([actor, profile])
    session.commit()
    embed_all_actors(actor)
    assert actor.id in {i for i, _ in embeddings.search_actors("anything", fake_vector())}

    profile.description = ""
    session.commit()
    assert embed_all_actors(actor) == []
    assert actor.id not in {i for i, _ in embeddings.search_actors("anything", fake_vector())}


def test_actor_found_by_a_word_in_its_profile(session, embedding_table):
    actor, other = ActorFactory(name="Plain"), ActorFactory(name="Other")
    profile = ActorProfileFactory(description="Worked at the bakery")
    profile.actor = actor
    session.add_all([actor, other, profile])
    session.commit()
    embed_all_actors(actor, other)
    hits = embeddings.search_actors("bakery", fake_vector())
    assert hits[0] == (actor.id, "keyword")
    assert (other.id, "keyword") not in hits


def test_actor_word_cap_counts_only_actors_the_roles_can_open(
    session, embedding_table, create_test_role, restrict_to_roles  # noqa: F811
):
    """The cap on word matches applies after access: matches a user may not open do not
    use it up."""
    word = "zq" + uuid.uuid4().hex[:8]  # no other actor in the shared test database has it
    hidden = [ActorFactory(name=f"{word} owner") for _ in range(5)]
    shown = ActorFactory(name=f"{word} worker")
    session.add_all([*hidden, shown])
    session.commit()
    for actor in hidden:
        restrict_to_roles(actor, ["TestRole"])
    embed_all_actors(*hidden, shown)
    with patch("enferno.utils.embeddings.KEYWORD_SCAN", 1):
        hits = dict(embeddings.search_actors(word, fake_vector(), roles=[], open_access=True))
    assert hits.get(shown.id) == "keyword"


def test_actor_word_match_needs_every_word_in_one_place(session, embedding_table):
    """All the words in the name or all in one profile is a word match; words split
    between them leave the actor to the meaning arm."""
    in_profile, split = ActorFactory(name="Plain"), ActorFactory(name="Baker")
    whole = ActorProfileFactory(description="A baker from Douma")
    whole.actor = in_profile
    half = ActorProfileFactory(description="Born in Douma")
    half.actor = split
    session.add_all([in_profile, split, whole, half])
    session.commit()
    embed_all_actors(in_profile, split)
    hits = dict(embeddings.search_actors("baker Douma", fake_vector()))
    assert hits[in_profile.id] == "keyword"
    assert hits.get(split.id) == "meaning"


def test_actor_search_ranks_only_actors_the_roles_can_open(
    session, embedding_table, create_test_role, restrict_to_roles  # noqa: F811
):
    opened, restricted = ActorFactory(), ActorFactory()
    session.add_all([opened, restricted])
    session.commit()
    restrict_to_roles(restricted, ["TestRole"])
    role_id = restricted.roles[0].id
    embed_all_actors(opened, restricted)

    def ids(roles, open_access=True):
        found = {
            i for i, _ in embeddings.search_actors("anything", fake_vector(), roles, open_access)
        }
        return found & {opened.id, restricted.id}

    assert ids(None) == {opened.id, restricted.id}
    assert ids([]) == {opened.id}
    assert ids([role_id]) == {opened.id, restricted.id}
    assert ids([], open_access=False) == set()
    assert ids([role_id], open_access=False) == {restricted.id}


def test_actor_search_leaves_out_actors_the_user_cannot_open(
    da_client, session, create_test_role, restrict_to_roles  # noqa: F811
):
    visible, secret = ActorFactory(), ActorFactory()
    session.add_all([visible, secret])
    session.commit()
    restrict_to_roles(secret, ["TestRole"])
    visible_id, secret_id = visible.id, secret.id  # the request detaches both

    with (
        patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": False}),
        worker_answers(fake_vector()),
        patch(
            "enferno.utils.embeddings.search_actors",
            return_value=[(secret_id, "keyword"), (visible_id, "meaning")],
        ),
    ):
        response = da_client.post(ACTOR_SEARCH, json={"q": [{"tsv": "detained teacher"}]})
    assert response.status_code == 200
    items = response.json["data"]["items"]
    assert [(item["id"], item["match"]) for item in items] == [(visible_id, "meaning")]

    from enferno.admin.models import Activity

    activity = session.query(Activity).order_by(Activity.id.desc()).first()
    assert (activity.action, activity.model) == ("SEARCH", "actor")


@pytest.mark.parametrize("exact_limit", [embeddings.FILTER_EXACT, 0])
@pytest.mark.parametrize("keep", ["both", "one", "none"])
def test_actor_search_ranks_within_the_other_filters(
    admin_client, session, embedding_table, exact_limit, keep
):
    wanted, other = ActorFactory(), ActorFactory()
    session.add_all([wanted, other])
    session.commit()
    wanted_id, other_id = wanted.id, other.id
    embed_all_actors(wanted, other)

    block = {"both": {}, "one": {"ids": [wanted_id]}, "none": {"ids": [0]}}[keep]
    expected = {"both": {wanted_id, other_id}, "one": {wanted_id}, "none": set()}[keep]
    with worker_answers(fake_vector()), patch.object(embeddings, "FILTER_EXACT", exact_limit):
        response = admin_client.post(ACTOR_SEARCH, json={"q": [{"tsv": "anything", **block}]})
    assert response.status_code == 200
    found = {item["id"] for item in response.json["data"]["items"]}
    assert found & {wanted_id, other_id} == expected


def test_actor_search_finds_words_before_the_first_actor_pass(session, embedding_table):
    session.execute(text("DROP TABLE actor_embedding"))
    session.commit()
    embeddings.create_actor_table()
    session.execute(text("DROP INDEX ix_actor_embedding_hnsw"))
    session.commit()
    actor = ActorFactory(name="Unindexed Person")
    session.add(actor)
    session.commit()
    assert embeddings.search_actors("unindexed", fake_vector()) == [(actor.id, "keyword")]


def test_actor_pass_has_its_own_lock(app):
    from enferno.tasks import ml

    with patch.object(embeddings, "acquire_lock", return_value=None) as acquire:
        ml.embed_pass.run(actors=True)
    acquire.assert_called_once_with(embeddings.ACTOR_LOCK)
