"""Search by meaning for bulletins and actors.

Embeddings live in their own tables (bulletin_embedding, document_embedding,
actor_embedding) and never change a record.
The model runs on this server: no record text leaves it. Only a Celery worker on the
`ai` queue (or the `flask ai` commands) loads the model, never a web worker.
"""

import html
import os
import re
import uuid

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from enferno.extensions import db, rds
from enferno.utils.logging_utils import get_logger
from enferno.utils.text_utils import normalize_arabic

logger = get_logger()

# Changing any of these three makes every stored embedding stale; the next pass
# re-embeds the whole archive, which takes days on a large one.
MODEL = "BAAI/bge-m3"
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
TEXT_VERSION = 1  # bump when bulletin_text() changes what gets embedded
ACTOR_TEXT_VERSION = 1  # bump when actor_text() changes what gets embedded
MODEL_ID = f"{MODEL}@{MODEL_REVISION}"  # stored with each embedding

DIMENSIONS = 1024
MAX_TOKENS = 512  # longer text is cut at the end
BATCH = 16  # records per embedding pass step; a search waits for at most one step
# Texts per model call. The model pads a call to its longest text and most bulletins are
# short, so small calls (sorted by length) keep one long record from slowing the rest.
ENCODE_BATCH = 4
SCAN = 20000  # ids checked per step

LOCK = "ai:embed:lock"  # one bulletin pass at a time
DOCUMENT_LOCK = "ai:embed:documents:lock"  # and one document pass, so neither waits for the other
ACTOR_LOCK = "ai:embed:actors:lock"  # and one actor pass

# Documents are the OCR text of media attached to bulletins. Changing PIECE_TOKENS,
# PIECE_OVERLAP, MAX_TOKENS or DOCUMENT_TEXT_VERSION makes every document embedding stale.
# MAX_PIECES can be raised freely: only the missing pieces are added.
DOCUMENT_TEXT_VERSION = 1
PIECE_TOKENS = 480  # the model reads MAX_TOKENS, two of them its own markers
PIECE_OVERLAP = 32  # tokens neighbouring pieces share, so a phrase on a boundary survives
# Hashed with the text, so pieces cut one way are never mixed with pieces cut another
DOCUMENT_VERSION = f"{DOCUMENT_TEXT_VERSION}:{PIECE_TOKENS}:{PIECE_OVERLAP}:{MAX_TOKENS}"
MAX_PIECES = int(os.environ.get("AI_MAX_PIECES", 8))  # per document; longer text is cut
MIN_WORDS = 5  # shorter OCR text is noise
DOCUMENT_BUDGET = 4  # pieces embedded per step; a search waits for at most one step
LOCK_TTL = 300  # shorter than the beat interval, so a failed pass does not block the next

_model = None


def load_model(download: bool = False):
    """The embedding model, loaded once per process. Never downloads unless asked."""
    global _model
    if _model is None:
        if not download:
            os.environ["HF_HUB_OFFLINE"] = "1"  # read when the library is imported
        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(int(os.environ.get("AI_THREADS", 4)))
        _model = SentenceTransformer(
            MODEL, revision=MODEL_REVISION, device="cpu", local_files_only=not download
        )
        _model.max_seq_length = MAX_TOKENS
    return _model


def embed(texts: list[str]) -> list[list[float]]:
    vectors = load_model().encode(
        texts, batch_size=ENCODE_BATCH, normalize_embeddings=True, show_progress_bar=False
    )
    return vectors.tolist()


def setup() -> None:
    """Create the embedding table. Needs the pgvector extension, which only a superuser can add."""
    if not db.session.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).scalar():
        raise RuntimeError(
            "pgvector is not installed in this database. Install the postgresql-<version>-pgvector "
            "package, run CREATE EXTENSION vector as a database superuser, then run this again."
        )
    db.session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS bulletin_embedding (
            bulletin_id INTEGER PRIMARY KEY REFERENCES bulletin(id) ON DELETE CASCADE,
            embedding vector({DIMENSIONS}) NOT NULL,
            model TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            embedded_at TIMESTAMP NOT NULL DEFAULT now()
        )
        """))
    # pgvector before 0.8.2 has a buffer overflow in parallel HNSW builds (CVE-2026-3172)
    db.session.execute(text("SET LOCAL max_parallel_maintenance_workers = 0"))
    db.session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_bulletin_embedding_hnsw "
            "ON bulletin_embedding USING hnsw (embedding vector_cosine_ops)"
        )
    )
    db.session.commit()
    create_document_table(index=True)
    create_actor_table(index=True)


# A table is searched once its index is there and valid.
_INDEX = "SELECT 1 FROM pg_index WHERE indexrelid = to_regclass(:name) AND {valid}"


def _index_ready(table: str) -> bool:
    return bool(
        db.session.execute(
            text(_INDEX.format(valid="indisvalid")), {"name": f"ix_{table}_hnsw"}
        ).scalar()
    )


def _create_table(table: str, columns: str, index: bool) -> None:
    """Create an embedding table that `setup` did not, as on a server set up before it existed.

    Needs no superuser. A new table gets its index at once. A table that is already there
    gets it only when `index` is set, from the command line: building it over many rows
    takes minutes and must not hold up the worker that answers searches. Until the index
    exists, the table is filled but not searched.
    """
    new = db.session.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar() is None
    db.session.execute(text(f"CREATE TABLE IF NOT EXISTS {table} ({columns})"))
    if new or index:
        name = f"ix_{table}_hnsw"
        # An interrupted build leaves an invalid index that IF NOT EXISTS would keep
        if db.session.execute(text(_INDEX.format(valid="NOT indisvalid")), {"name": name}).scalar():
            db.session.execute(text(f"DROP INDEX {name}"))
        # pgvector before 0.8.2 has a buffer overflow in parallel HNSW builds (CVE-2026-3172)
        db.session.execute(text("SET LOCAL max_parallel_maintenance_workers = 0"))
        db.session.execute(
            text(
                f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING hnsw (embedding vector_cosine_ops)"
            )
        )
    db.session.commit()


def create_document_table(index: bool = False) -> None:
    """The table for document embeddings, one row per piece of a document.

    `pieces` is how many pieces the whole document has, which may be more than are stored.
    """
    _create_table(
        "document_embedding",
        f"""
            extraction_id INTEGER NOT NULL REFERENCES extraction(id) ON DELETE CASCADE,
            piece SMALLINT NOT NULL,
            pieces INTEGER NOT NULL,
            embedding vector({DIMENSIONS}) NOT NULL,
            model TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            embedded_at TIMESTAMP NOT NULL DEFAULT now(),
            PRIMARY KEY (extraction_id, piece)
        """,
        index,
    )


def create_actor_table(index: bool = False) -> None:
    """The table for actor embeddings, one row per actor."""
    _create_table(
        "actor_embedding",
        f"""
            actor_id INTEGER PRIMARY KEY REFERENCES actor(id) ON DELETE CASCADE,
            embedding vector({DIMENSIONS}) NOT NULL,
            model TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            embedded_at TIMESTAMP NOT NULL DEFAULT now()
        """,
        index,
    )


# Only the bulletin's own text is embedded. Sources, labels and locations stay search
# filters: in the text they would group records by where they came from, and renaming
# one label would make every bulletin that carries it stale.
_STALE = """
SELECT h.* FROM (
    SELECT id, title, title_ar, description,
           md5(concat_ws(chr(31), :version, title, coalesce(title_ar, ''),
                         coalesce(description, ''))) AS text_hash
    FROM bulletin
    WHERE id > :after AND id <= :last AND deleted = false
) h
LEFT JOIN bulletin_embedding e ON e.bulletin_id = h.id
WHERE e.bulletin_id IS NULL OR e.text_hash <> h.text_hash OR e.model <> :model
ORDER BY h.id
LIMIT :batch
"""

_UPSERT = """
INSERT INTO bulletin_embedding (bulletin_id, embedding, model, text_hash)
VALUES (:id, CAST(:vec AS vector), :model, :hash)
ON CONFLICT (bulletin_id) DO UPDATE
SET embedding = EXCLUDED.embedding, model = EXCLUDED.model,
    text_hash = EXCLUDED.text_hash, embedded_at = now()
"""


# An actor is embedded by its names and the descriptions of its profiles. Other fields
# (sex, origin, occupation, labels) stay search filters, as for bulletins.
_ACTOR_STALE = """
SELECT h.* FROM (
    SELECT a.id, a.name, a.name_ar, p.descriptions,
           md5(concat_ws(chr(31), :version, coalesce(a.name, ''), coalesce(a.name_ar, ''),
                         coalesce(p.descriptions, ''))) AS text_hash
    FROM actor a
    LEFT JOIN LATERAL (
        SELECT string_agg(description, chr(30) ORDER BY id) AS descriptions
        FROM actor_profile WHERE actor_id = a.id AND deleted = false
    ) p ON true
    WHERE a.id > :after AND a.id <= :last AND a.deleted = false
) h
LEFT JOIN actor_embedding e ON e.actor_id = h.id
WHERE e.actor_id IS NULL OR e.text_hash <> h.text_hash OR e.model <> :model
ORDER BY h.id
LIMIT :batch
"""

_ACTOR_UPSERT = """
INSERT INTO actor_embedding (actor_id, embedding, model, text_hash)
VALUES (:id, CAST(:vec AS vector), :model, :hash)
ON CONFLICT (actor_id) DO UPDATE
SET embedding = EXCLUDED.embedding, model = EXCLUDED.model,
    text_hash = EXCLUDED.text_hash, embedded_at = now()
"""


def _plain(markup: str | None) -> str:
    """Text without HTML tags, entities or runs of whitespace."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup or "")).split())


def _names(*names: str | None) -> list[str]:
    """Each distinct name once, in order."""
    return list(dict.fromkeys(n.strip() for n in names if n and n.strip()))


def bulletin_text(row) -> str:
    """The text embedded for one bulletin: titles first, so a long description is what gets cut."""
    return "\n".join(p for p in (*_names(row.title, row.title_ar), _plain(row.description)) if p)


def actor_text(row) -> str:
    """The text embedded for one actor: names first, then each profile's description."""
    descriptions = [_plain(d) for d in (row.descriptions or "").split(chr(30))]
    return "\n".join(p for p in (*_names(row.name, row.name_ar), *descriptions) if p)


def embed_step(after_id: int = 0, actors: bool = False) -> int | None:
    """Embed up to BATCH stale bulletins (or actors) among the next SCAN ids after `after_id`.

    Returns the id to continue from, or None when the pass has reached the end.
    Each step commits, so a stopped pass loses nothing and a new pass skips what is current.
    """
    table, stale, upsert, to_text, version = (
        ("actor", _ACTOR_STALE, _ACTOR_UPSERT, actor_text, ACTOR_TEXT_VERSION)
        if actors
        else ("bulletin", _STALE, _UPSERT, bulletin_text, TEXT_VERSION)
    )
    if actors and after_id == 0:
        create_actor_table()
    last = db.session.execute(
        text(
            f"SELECT max(id) FROM (SELECT id FROM {table} WHERE id > :after "
            "ORDER BY id LIMIT :scan) ids"
        ),
        {"after": after_id, "scan": SCAN},
    ).scalar()
    if last is None:
        return None
    rows = db.session.execute(
        text(stale),
        {
            "after": after_id,
            "last": last,
            "version": str(version),
            "model": MODEL_ID,
            "batch": BATCH,
        },
    ).fetchall()
    # A record with no text at all gets no embedding and is looked at again next pass.
    todo = [(r, t) for r in rows if (t := to_text(r))]
    if len(todo) < len(rows):
        # One that lost its text must not stay findable by what it used to say
        kept = {r.id for r, _ in todo}
        db.session.execute(
            text(f"DELETE FROM {table}_embedding WHERE {table}_id = ANY(:ids)"),
            {"ids": [r.id for r in rows if r.id not in kept]},
        )
    if todo:
        vectors = embed([t for _, t in todo])
        db.session.execute(
            text(upsert),
            [
                {"id": r.id, "vec": str(v), "model": MODEL_ID, "hash": r.text_hash}
                for (r, _), v in zip(todo, vectors)
            ],
        )
    db.session.commit()
    return rows[-1].id if len(rows) == BATCH else last


# A document counts while its OCR text is readable and its media and bulletin are live.
_DOCUMENT = """
    FROM extraction x
    JOIN media m ON m.id = x.media_id AND m.deleted = false
    JOIN bulletin b ON b.id = m.bulletin_id AND b.deleted = false
    WHERE x.status = 'processed' AND x.word_count >= :min_words AND x.text IS NOT NULL
"""

# `have` is how many pieces are stored and still current: 0 embeds the document afresh.
_DOCUMENT_STALE = f"""
SELECT h.id, h.text, h.text_hash,
       CASE WHEN e.text_hash = h.text_hash AND e.model = :model THEN e.have ELSE 0 END AS have
FROM (
    SELECT x.id, x.text, md5(concat_ws(chr(31), :version, x.text)) AS text_hash
    {_DOCUMENT} AND x.id > :after AND x.id <= :last
) h
LEFT JOIN (
    SELECT extraction_id, count(*) AS have, min(pieces) AS pieces,
           min(text_hash) AS text_hash, min(model) AS model
    FROM document_embedding
    WHERE extraction_id > :after AND extraction_id <= :last
    GROUP BY extraction_id
) e ON e.extraction_id = h.id
WHERE e.extraction_id IS NULL OR e.text_hash <> h.text_hash OR e.model <> :model
   OR e.have < least(e.pieces, :max_pieces)
ORDER BY h.id
LIMIT :batch
"""

_DOCUMENT_GONE = f"""
DELETE FROM document_embedding d
WHERE d.extraction_id > :after AND d.extraction_id <= :last
  AND NOT EXISTS (SELECT 1 {_DOCUMENT} AND x.id = d.extraction_id)
"""

_DOCUMENT_INSERT = """
INSERT INTO document_embedding (extraction_id, piece, pieces, embedding, model, text_hash)
VALUES (:id, :piece, :pieces, CAST(:vec AS vector), :model, :hash)
"""


def _token_spans(document: str) -> list[tuple[int, int]]:
    """Where each model token starts and ends in the text."""
    tokenizer = load_model().tokenizer
    return tokenizer(
        document,
        add_special_tokens=False,
        return_offsets_mapping=True,
        truncation=False,
        verbose=False,  # no warning for text longer than the model reads: it is cut here
    )["offset_mapping"]


def document_pieces(document: str) -> list[str]:
    """Cut a document into pieces the model reads whole. Most documents are one piece."""
    spans = _token_spans(document)
    if not spans:
        return []
    if len(spans) <= MAX_TOKENS - 2:
        return [document]
    starts = range(0, len(spans) - PIECE_OVERLAP, PIECE_TOKENS - PIECE_OVERLAP)
    return [document[spans[s][0] : spans[min(s + PIECE_TOKENS, len(spans)) - 1][1]] for s in starts]


def embed_documents_step(after_id: int = 0) -> int | None:
    """Embed up to DOCUMENT_BUDGET pieces of stale documents among the next SCAN ids.

    Works like embed_step, over extractions. Returns the id to continue from, or None
    at the end. A long document is embedded over several steps.
    """
    if after_id == 0:
        create_document_table()
    last = db.session.execute(
        text(
            "SELECT max(id) FROM (SELECT id FROM extraction WHERE id > :after "
            "ORDER BY id LIMIT :scan) ids"
        ),
        {"after": after_id, "scan": SCAN},
    ).scalar()
    if last is None:
        return None
    window = {"after": after_id, "last": last, "min_words": MIN_WORDS}
    rows = db.session.execute(
        text(_DOCUMENT_STALE),
        {
            **window,
            "version": DOCUMENT_VERSION,
            "model": MODEL_ID,
            "max_pieces": MAX_PIECES,
            "batch": DOCUMENT_BUDGET,
        },
    ).fetchall()
    db.session.commit()
    done = _embed_documents(rows, last)
    # Documents that left the search: marked unreadable, deleted, or detached
    db.session.execute(text(_DOCUMENT_GONE), {**window, "last": done})
    db.session.commit()
    return done


def _embed_documents(rows: list, last: int) -> int:
    """Embed the pieces the rows still need, within the budget. Returns the id reached."""
    budget = DOCUMENT_BUDGET
    for r in rows:
        pieces = document_pieces(r.text)
        wanted = min(len(pieces), MAX_PIECES)
        todo = pieces[r.have : min(wanted, r.have + budget)]
        vectors = embed(todo) if todo else []
        try:
            if r.have == 0:  # new or changed, or text the model reads nothing in
                db.session.execute(
                    text("DELETE FROM document_embedding WHERE extraction_id = :id"), {"id": r.id}
                )
            if todo:
                db.session.execute(
                    text(_DOCUMENT_INSERT),
                    [
                        {
                            "id": r.id,
                            "piece": r.have + n,
                            "pieces": len(pieces),
                            "vec": str(v),
                            "model": MODEL_ID,
                            "hash": r.text_hash,
                        }
                        for n, v in enumerate(vectors)
                    ],
                )
            db.session.commit()
        except IntegrityError as e:
            db.session.rollback()
            if getattr(e.orig, "pgcode", None) != "23503":  # foreign key violation
                raise
            # OCR ran again while this was embedding: the next pass sees the new text
            wanted = 0
        budget -= len(todo)
        if r.have + len(todo) < wanted:
            return r.id - 1  # the rest of this document comes first in the next step
        if budget <= 0 and r is not rows[-1]:
            return r.id
    return rows[-1].id if len(rows) == DOCUMENT_BUDGET else last


# Renew or release the lock only while this pass still owns it: a pass that stalled past
# the TTL must not touch the lock of the pass that replaced it.
_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call(ARGV[2], KEYS[1], unpack(ARGV, 3))
end
return 0
"""


def acquire_lock(lock: str = LOCK) -> str | None:
    """Take a pass's lock. Returns the owner token, or None if it is held."""
    token = uuid.uuid4().hex
    return token if rds.set(lock, token, nx=True, ex=LOCK_TTL) else None


def renew_lock(token: str, lock: str = LOCK) -> bool:
    return bool(rds.eval(_IF_OWNER, 1, lock, token, "expire", LOCK_TTL))


def release_lock(token: str, lock: str = LOCK) -> None:
    rds.eval(_IF_OWNER, 1, lock, token, "del")


RRF_K = 60  # standard reciprocal-rank-fusion constant
CANDIDATES = 200  # per arm; also the HNSW search width
# Nearest embeddings read before the access filter when the user cannot open every record,
# so restricted records do not crowd out the ones they can open. 1000 is the HNSW maximum.
RESTRICTED_FETCH = 1000
# Cap on keyword matches ranked. Needed: a query of one common word ("in", "the") matches
# a million records, and ranking them all takes 10 to 60 s. Normal queries match far fewer.
KEYWORD_SCAN = 2000
# Weight of a keyword match whose words are not all in the title. Words scattered through a
# long description say little about the record, so they count less than a title or meaning match.
KEYWORD_BODY_WEIGHT = 0.5
# Filters that match up to this many records are ranked exactly, over those records alone.
# Above it the index is read at its widest and the caller keeps the hits that pass the filter.
FILTER_EXACT = 20000
FILTER_WIDE = 1000  # candidates per arm in that case; the HNSW maximum

# Bulletins by their nearest document piece. A bulletin with several documents or
# pieces counts once, at its best distance.
_DOCUMENT_ARM = f"""
doc AS (
    SELECT d.id, MIN(n.distance) AS distance, true AS document
    FROM (SELECT extraction_id, embedding <=> CAST(:vec AS vector) AS distance
          FROM {{documents}} ORDER BY distance LIMIT :doc_fetch) n
    CROSS JOIN LATERAL (
        SELECT b.id {_DOCUMENT} AND x.id = n.extraction_id AND {{access}} AND {{scope}}
    ) d
    GROUP BY d.id ORDER BY distance, d.id LIMIT :k
),"""

# Two rankings fused by reciprocal rank: meaning and keywords. Meaning is the distance
# from the query to a record's own text or, where documents are indexed, to the nearest
# piece of one of its documents, whichever is closer: distances from one model compare,
# so a document lists a record only when it really is the closer match. Keywords are
# trigram matches on the Arabic-normalized search column (exact names, numbers).
_HYBRID = """
WITH vec AS (
    SELECT b.id, n.distance, false AS document
    FROM (SELECT bulletin_id, embedding <=> CAST(:vec AS vector) AS distance
          FROM {embeddings} ORDER BY distance LIMIT :fetch) n
    JOIN bulletin b ON b.id = n.bulletin_id
    WHERE b.deleted = false AND {access} AND {own}
    ORDER BY n.distance, b.id LIMIT :k
),{document_arm}
sem AS (
    SELECT id, document, ROW_NUMBER() OVER (ORDER BY distance, id) AS r
    FROM (SELECT DISTINCT ON (id) id, distance, document
          FROM (SELECT * FROM vec{document_union}) candidates
          ORDER BY id, distance, document) closest
    ORDER BY distance, id LIMIT :k
),
kw AS (
    SELECT id, in_title,
           ROW_NUMBER() OVER (ORDER BY in_title DESC, similarity DESC, id DESC) AS r
    FROM (SELECT id, ({title_filter}) AS in_title,
                 -- titles only: scoring a long description re-reads all of it per match
                 word_similarity(:q, normalize_arabic_text(concat_ws(' ', title, title_ar)))
                     AS similarity
          FROM (SELECT id, title, title_ar FROM bulletin b
                WHERE deleted = false AND {access} AND {scope} AND {own} AND {keyword_filter}
                LIMIT :scan) matches
          ORDER BY in_title DESC, similarity DESC, id DESC LIMIT :k) ranked
)
SELECT u.id,
       CASE WHEN BOOL_OR(u.arm = 'keyword') THEN 'keyword'
            WHEN BOOL_OR(u.arm = 'document') THEN 'document'
            ELSE 'meaning' END AS match
FROM (SELECT id, r, CASE WHEN document THEN 'document' ELSE 'meaning' END AS arm,
             1.0 AS weight FROM sem
      UNION ALL
      SELECT id, r, 'keyword', CASE WHEN in_title THEN 1.0 ELSE :body_weight END FROM kw) u
GROUP BY u.id
ORDER BY SUM(u.weight / (:rrf_k + u.r)) DESC, u.id DESC
LIMIT :k
"""


# What User.can_access allows for a bulletin, as SQL: a shared role, or no roles at all
# when access control is not restrictive.
_ACCESS = """(
    EXISTS (SELECT 1 FROM bulletin_roles br
            WHERE br.bulletin_id = b.id AND br.role_id = ANY(:roles))
    OR (:open AND NOT EXISTS (SELECT 1 FROM bulletin_roles br WHERE br.bulletin_id = b.id))
)"""


def _word_match(term: str, param: str, column: str = "search") -> str:
    """SQL true when `column` contains `term`.

    Normalizing only rewrites Arabic letters and digits, so it cannot change whether a word
    of Latin letters matches, short of an Arabic mark inside a Latin word (none in a 2%
    sample of a 2.5M-record archive). Such words are matched on the raw text and its own index:
    the normalized match recomputes normalize_arabic_text over the whole text once per
    word, which takes seconds on long records.
    """
    if re.fullmatch(r"[A-Za-z]+", term):
        return f"{column} ILIKE :{param}"
    return f"normalize_arabic_text({column}) ILIKE :{param}"


def _params(query: str, vector: list[float], roles: list[int] | None, k: int):
    """Parameters both searches share, and the query's words."""
    from enferno.utils.search_utils import escape_like

    normalized = normalize_arabic(query)
    terms = list(dict.fromkeys(t for t in normalized.split() if len(t) > 1))
    params = {
        "vec": str(vector),
        "q": normalized,
        "k": k,
        "fetch": k if roles is None else max(k, RESTRICTED_FETCH),
        "scan": KEYWORD_SCAN,
        "rrf_k": RRF_K,
        "body_weight": KEYWORD_BODY_WEIGHT,
    }
    params.update({f"t{i}": f"%{escape_like(t)}%" for i, t in enumerate(terms)})
    return params, terms


def _all(terms: list[str], condition) -> str:
    """SQL true when condition(word, parameter name) holds for every word; false for none."""
    return " AND ".join(condition(t, f"t{i}") for i, t in enumerate(terms)) or "false"


def search(
    query: str,
    vector: list[float],
    roles: list[int] | None = None,
    open_access: bool = True,
    ids: list[int] | None = None,
    k: int = CANDIDATES,
    documents: bool = True,
    only_documents: bool = False,
) -> list[tuple[int, str]]:
    """Bulletins ranked for `query`, best first: (id, why it is listed).

    The reason is "keyword" when its words matched, "meaning" when its own text is
    close in meaning, and "document" when the text of one of its documents is closer.

    `roles` are the user's role ids, or None for a user who may open every record;
    `open_access` says whether records without roles are open to all. Candidates are
    filtered here so the ranking is over records the user can open. The caller still
    checks each record with can_access before returning it.

    `ids` limits the search to those bulletins and ranks them exactly, without the index.
    `k` is how many candidates each ranking contributes, and the most rows returned.
    `documents` is False for a user who may not see media: document text is then not searched.
    `only_documents` ranks by document text alone: no record's own text, no keywords.
    """
    params, terms = _params(query, vector, roles, k)
    keyword_filter = _all(terms, _word_match)
    title_filter = _all(
        terms, lambda _, p: f"normalize_arabic_text(concat_ws(' ', title, title_ar)) ILIKE :{p}"
    )
    access = "true"
    if roles is not None:
        access = _ACCESS
        params.update({"roles": roles, "open": open_access})
    embedded, scope = "bulletin_embedding", "true"
    if ids is not None:
        # OFFSET 0 keeps the planner from walking the index and dropping rows after it:
        # the listed records are read by key and sorted by their true distance.
        embedded = (
            "(SELECT bulletin_id, embedding FROM bulletin_embedding"
            " WHERE bulletin_id = ANY(:ids) OFFSET 0) listed"
        )
        scope = "b.id = ANY(:ids)"
        params.update({"ids": ids, "fetch": max(len(ids), 1)})
    db.session.execute(text("SET LOCAL statement_timeout = 10000"))
    document_arm = document_union = ""
    if documents and _index_ready("document_embedding"):
        documents = "document_embedding"
        if ids is not None:
            documents = (
                "(SELECT e.extraction_id, e.embedding FROM document_embedding e"
                " JOIN extraction x ON x.id = e.extraction_id"
                " JOIN media m ON m.id = x.media_id"
                " WHERE m.bulletin_id = ANY(:ids) OFFSET 0) listed"
            )
        document_arm = _DOCUMENT_ARM.format(documents=documents, access=access, scope=scope)
        document_union = " UNION ALL SELECT * FROM doc"
        # More pieces than bulletins are read: a document can have several pieces.
        # Listed records are ranked exactly, so every one of their pieces is read.
        doc_fetch = None if ids is not None else min(max(params["fetch"], 2 * k), 1000)
        params.update({"doc_fetch": doc_fetch, "min_words": MIN_WORDS})
    if only_documents and not document_arm:
        return []
    # HNSW returns at most ef_search rows, 40 by default.
    width = min(max(params["fetch"], params.get("doc_fetch") or 0), 1000)
    db.session.execute(text(f"SET LOCAL hnsw.ef_search = {width}"))
    rows = db.session.execute(
        text(
            _HYBRID.format(
                keyword_filter=keyword_filter,
                title_filter=title_filter,
                access=access,
                embeddings=embedded,
                scope=scope,
                own="false" if only_documents else "true",
                document_arm=document_arm,
                document_union=document_union,
            )
        ),
        params,
    )
    return [(r.id, r.match) for r in rows]


# What User.can_access allows for an actor, as SQL.
_ACTOR_ACCESS = """(
    EXISTS (SELECT 1 FROM actor_roles ar
            WHERE ar.actor_id = a.id AND ar.role_id = ANY(:roles))
    OR (:open AND NOT EXISTS (SELECT 1 FROM actor_roles ar WHERE ar.actor_id = a.id))
)"""

# An actor's words are in its own search column (names, comments) or in one of its
# profiles' (description, origin id). All the words must be in one of them: each side
# then reads its own index and stops at KEYWORD_SCAN, as the bulletin search does.
# Collecting every actor with each word first took over 10 s for a common word.
# Access and scope are checked inside each side, before the cap, so a restricted user
# is not left with 2000 matches they may not open.
_ACTOR_WORD = """a.id IN (
    (SELECT a.id FROM actor a
     WHERE a.deleted = false AND {access} AND {scope} AND {actor} LIMIT :scan)
    UNION
    (SELECT a.id FROM actor_profile p JOIN actor a ON a.id = p.actor_id
     WHERE p.deleted = false AND a.deleted = false AND {access} AND {scope} AND {profile}
     LIMIT :scan)
)"""

# As for bulletins, without documents: meaning and keywords fused by reciprocal rank.
# A keyword match on the names counts fully, one in the profiles at KEYWORD_BODY_WEIGHT.
_ACTOR_HYBRID = """
WITH vec AS (
    SELECT a.id, ROW_NUMBER() OVER (ORDER BY n.distance, a.id) AS r
    FROM (SELECT actor_id, embedding <=> CAST(:vec AS vector) AS distance
          FROM {embeddings} ORDER BY distance LIMIT :fetch) n
    JOIN actor a ON a.id = n.actor_id
    WHERE a.deleted = false AND {access}
    ORDER BY n.distance, a.id LIMIT :k
),
kw AS (
    SELECT id, in_name,
           ROW_NUMBER() OVER (ORDER BY in_name DESC, similarity DESC, id DESC) AS r
    FROM (SELECT id, ({name_filter}) AS in_name,
                 word_similarity(:q, normalize_arabic_text(concat_ws(' ', name, name_ar)))
                     AS similarity
          FROM (SELECT a.id, a.name, a.name_ar FROM actor a
                WHERE a.deleted = false AND {access} AND {scope} AND {keyword_filter}
                LIMIT :scan) matches
          ORDER BY in_name DESC, similarity DESC, id DESC LIMIT :k) ranked
)
SELECT u.id, CASE WHEN BOOL_OR(u.arm = 'keyword') THEN 'keyword' ELSE 'meaning' END AS match
FROM (SELECT id, r, 'meaning' AS arm, 1.0 AS weight FROM vec
      UNION ALL
      SELECT id, r, 'keyword', CASE WHEN in_name THEN 1.0 ELSE :body_weight END FROM kw) u
GROUP BY u.id
ORDER BY SUM(u.weight / (:rrf_k + u.r)) DESC, u.id DESC
LIMIT :k
"""


def search_actors(
    query: str,
    vector: list[float],
    roles: list[int] | None = None,
    open_access: bool = True,
    ids: list[int] | None = None,
    k: int = CANDIDATES,
) -> list[tuple[int, str]]:
    """Actors ranked for `query`, best first: (id, "keyword" or "meaning").

    Arguments as for `search`. Until the actor index exists (the first actor pass creates
    it) actors are found by their words only.
    """
    params, terms = _params(query, vector, roles, k)
    access = "true"
    if roles is not None:
        access = _ACTOR_ACCESS
        params.update({"roles": roles, "open": open_access})
    embedded, scope = "actor_embedding", "true"
    if ids is not None:
        # OFFSET 0: read the listed records by key and sort them by their true distance
        embedded = (
            "(SELECT actor_id, embedding FROM actor_embedding"
            " WHERE actor_id = ANY(:ids) OFFSET 0) listed"
        )
        scope = "a.id = ANY(:ids)"
        params.update({"ids": ids, "fetch": max(len(ids), 1)})
    db.session.execute(text("SET LOCAL statement_timeout = 10000"))
    if not _index_ready("actor_embedding"):
        embedded = "(SELECT NULL::integer AS actor_id, NULL::vector AS embedding WHERE false) none"
    # HNSW returns at most ef_search rows, 40 by default.
    db.session.execute(text(f"SET LOCAL hnsw.ef_search = {min(params['fetch'], 1000)}"))
    rows = db.session.execute(
        text(
            _ACTOR_HYBRID.format(
                embeddings=embedded,
                access=access,
                scope=scope,
                keyword_filter=(
                    _ACTOR_WORD.format(
                        actor=_all(terms, lambda t, p: _word_match(t, p, "a.search")),
                        profile=_all(terms, lambda t, p: _word_match(t, p, "p.search")),
                        access=access,
                        scope=scope,
                    )
                    if terms
                    else "false"
                ),
                name_filter=_all(
                    terms,
                    lambda _, p: f"normalize_arabic_text(concat_ws(' ', name, name_ar)) ILIKE :{p}",
                ),
            )
        ),
        params,
    )
    return [(r.id, r.match) for r in rows]
