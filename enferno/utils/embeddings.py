"""Search by meaning for bulletins.

Embeddings live in their own table (bulletin_embedding) and never change a record.
The model runs on this server: no record text leaves it. Only a Celery worker on the
`ai` queue (or the `flask ai` commands) loads the model, never a web worker.
"""

import html
import os
import re
import uuid

from sqlalchemy import text

from enferno.extensions import db, rds
from enferno.utils.logging_utils import get_logger
from enferno.utils.text_utils import normalize_arabic

logger = get_logger()

# Changing any of these three makes every stored embedding stale; the next pass
# re-embeds the whole archive, which takes days on a large one.
MODEL = "BAAI/bge-m3"
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
TEXT_VERSION = 1  # bump when bulletin_text() changes what gets embedded
MODEL_ID = f"{MODEL}@{MODEL_REVISION}"  # stored with each embedding

DIMENSIONS = 1024
MAX_TOKENS = 512  # longer text is cut at the end
BATCH = 16  # records per embedding pass step; a search waits for at most one step
# Texts per model call. The model pads a call to its longest text and most bulletins are
# short, so small calls (sorted by length) keep one long record from slowing the rest.
ENCODE_BATCH = 4
SCAN = 20000  # ids checked per step

LOCK = "ai:embed:lock"  # one embedding pass at a time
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
    db.session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_bulletin_embedding_hnsw "
            "ON bulletin_embedding USING hnsw (embedding vector_cosine_ops)"
        )
    )
    db.session.commit()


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


def bulletin_text(row) -> str:
    """The text embedded for one bulletin: titles first, so a long description is what gets cut."""
    description = html.unescape(re.sub(r"<[^>]+>", " ", row.description or ""))
    titles = dict.fromkeys(t.strip() for t in (row.title, row.title_ar) if t and t.strip())
    return "\n".join(p for p in (*titles, " ".join(description.split())) if p)


def embed_step(after_id: int = 0) -> int | None:
    """Embed up to BATCH stale bulletins among the next SCAN ids after `after_id`.

    Returns the id to continue from, or None when the pass has reached the end.
    Each step commits, so a stopped pass loses nothing and a new pass skips what is current.
    """
    last = db.session.execute(
        text(
            "SELECT max(id) FROM (SELECT id FROM bulletin WHERE id > :after "
            "ORDER BY id LIMIT :scan) ids"
        ),
        {"after": after_id, "scan": SCAN},
    ).scalar()
    if last is None:
        return None
    rows = db.session.execute(
        text(_STALE),
        {
            "after": after_id,
            "last": last,
            "version": str(TEXT_VERSION),
            "model": MODEL_ID,
            "batch": BATCH,
        },
    ).fetchall()
    # A bulletin with no text at all gets no embedding and is looked at again next pass.
    todo = [(r, t) for r in rows if (t := bulletin_text(r))]
    if todo:
        vectors = embed([t for _, t in todo])
        db.session.execute(
            text(_UPSERT),
            [
                {"id": r.id, "vec": str(v), "model": MODEL_ID, "hash": r.text_hash}
                for (r, _), v in zip(todo, vectors)
            ],
        )
    db.session.commit()
    return rows[-1].id if len(rows) == BATCH else last


# Renew or release the lock only while this pass still owns it: a pass that stalled past
# the TTL must not touch the lock of the pass that replaced it.
_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call(ARGV[2], KEYS[1], unpack(ARGV, 3))
end
return 0
"""


def acquire_lock() -> str | None:
    """Take the single embedding-pass lock. Returns the owner token, or None if it is held."""
    token = uuid.uuid4().hex
    return token if rds.set(LOCK, token, nx=True, ex=LOCK_TTL) else None


def renew_lock(token: str) -> bool:
    return bool(rds.eval(_IF_OWNER, 1, LOCK, token, "expire", LOCK_TTL))


def release_lock(token: str) -> None:
    rds.eval(_IF_OWNER, 1, LOCK, token, "del")


RRF_K = 60  # standard reciprocal-rank-fusion constant
CANDIDATES = 200  # per arm; also the HNSW search width
# Nearest embeddings read before the access filter when the user cannot open every record,
# so restricted records do not crowd out the ones they can open. 1000 is the HNSW maximum.
RESTRICTED_FETCH = 1000
KEYWORD_SCAN = 2000  # cap on keyword matches ranked, so a common word stays fast
# Weight of a keyword match whose words are not all in the title. Words scattered through a
# long description say little about the record, so they count less than a title or meaning match.
KEYWORD_BODY_WEIGHT = 0.5
# Filters that match up to this many records are ranked exactly, over those records alone.
# Above it the index is read at its widest and the caller keeps the hits that pass the filter.
FILTER_EXACT = 20000
FILTER_WIDE = 1000  # candidates per arm in that case; the HNSW maximum

# Two rankings fused by reciprocal rank: nearest embeddings (meaning) and trigram
# keyword matches on the Arabic-normalized search column (exact names, numbers).
_HYBRID = """
WITH vec AS (
    SELECT id, ROW_NUMBER() OVER (ORDER BY distance) AS r
    FROM (SELECT b.id, n.distance
          FROM (SELECT bulletin_id, embedding <=> CAST(:vec AS vector) AS distance
                FROM {embeddings} ORDER BY distance LIMIT :fetch) n
          JOIN bulletin b ON b.id = n.bulletin_id
          WHERE b.deleted = false AND {access}
          ORDER BY n.distance LIMIT :k) nearest
),
kw AS (
    SELECT id, in_title,
           ROW_NUMBER() OVER (ORDER BY in_title DESC, similarity DESC, id DESC) AS r
    FROM (SELECT id, ({title_filter}) AS in_title,
                 word_similarity(:q, normalize_arabic_text(search)) AS similarity
          FROM (SELECT id, search, title, title_ar FROM bulletin b
                WHERE deleted = false AND {access} AND {scope} AND {keyword_filter}
                LIMIT :scan) matches
          ORDER BY in_title DESC, similarity DESC, id DESC LIMIT :k) ranked
)
SELECT u.id, BOOL_OR(u.keyword) AS keyword
FROM (SELECT id, r, false AS keyword, 1.0 AS weight FROM vec
      UNION ALL
      SELECT id, r, true, CASE WHEN in_title THEN 1.0 ELSE :body_weight END FROM kw) u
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


def search(
    query: str,
    vector: list[float],
    roles: list[int] | None = None,
    open_access: bool = True,
    ids: list[int] | None = None,
    k: int = CANDIDATES,
) -> list[tuple[int, bool]]:
    """Bulletins ranked for `query`, best first: (id, whether the keyword half matched it).

    `roles` are the user's role ids, or None for a user who may open every record;
    `open_access` says whether records without roles are open to all. Candidates are
    filtered here so the ranking is over records the user can open. The caller still
    checks each record with can_access before returning it.

    `ids` limits the search to those bulletins and ranks them exactly, without the index.
    `k` is how many candidates each half contributes, and the most rows returned.
    """
    from enferno.utils.search_utils import escape_like

    normalized = normalize_arabic(query)
    terms = [t for t in normalized.split() if len(t) > 1]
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
    keyword_filter = (
        " AND ".join(f"normalize_arabic_text(search) ILIKE :t{i}" for i in range(len(terms)))
        or "false"
    )
    title_filter = (
        " AND ".join(
            f"normalize_arabic_text(concat_ws(' ', title, title_ar)) ILIKE :t{i}"
            for i in range(len(terms))
        )
        or "false"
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
    # HNSW returns at most ef_search rows, 40 by default.
    db.session.execute(text(f"SET LOCAL hnsw.ef_search = {min(params['fetch'], 1000)}"))
    rows = db.session.execute(
        text(
            _HYBRID.format(
                keyword_filter=keyword_filter,
                title_filter=title_filter,
                access=access,
                embeddings=embedded,
                scope=scope,
            )
        ),
        params,
    )
    return [(r.id, r.keyword) for r in rows]
