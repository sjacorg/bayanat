# -*- coding: utf-8 -*-
import os

from celery.signals import worker_ready

from enferno.tasks import celery, cfg
from enferno.utils.logging_utils import get_logger
from flask import current_app

logger = get_logger("celery.tasks.ml")


@celery.task
def load_whisper_model():
    if not current_app.config.get("HAS_WHISPER"):
        logger.warning("Whisper not available, skipping model load.")
        return
    try:
        # check if whisper is already downloaded
        whisper_model = cfg.WHISPER_MODEL
        if os.path.exists(
            os.path.expanduser(f"~/.cache/whisper/{whisper_model}.pt")
        ) and os.path.isfile(os.path.expanduser(f"~/.cache/whisper/{whisper_model}.pt")):
            logger.info("Whisper model already downloaded")
            return
        logger.info("Downloading Whisper model...")
        import whisper

        whisper.load_model(whisper_model)
        logger.info("Whisper model loaded successfully")
    except Exception as e:
        logger.error(f"Failed to load Whisper model: {e}")


@worker_ready.connect
def load_whisper_model_on_startup(sender, **kwargs):
    if cfg.TRANSCRIPTION_ENABLED:
        load_whisper_model.delay()
    else:
        logger.info("Whisper model not loaded, transcription is disabled")


@celery.task
def embed_query(text: str) -> list[float]:
    """Embed a search query. Runs on the `ai` queue so one process holds the model."""
    from enferno.utils.embeddings import embed

    return embed([text])[0]


@celery.task(bind=True)
def embed_pass(
    self,
    after_id: int = 0,
    token: str | None = None,
    documents: bool = False,
    actors: bool = False,
) -> None:
    """Bring embeddings up to date, one small step per task so searches run in between.

    Bulletins, documents and actors each have their own pass and lock, so a long
    document run does not hold up new bulletins.
    """
    from functools import partial

    from enferno.utils import embeddings

    if documents:
        lock, step = embeddings.DOCUMENT_LOCK, embeddings.embed_documents_step
    elif actors:
        lock, step = embeddings.ACTOR_LOCK, partial(embeddings.embed_step, actors=True)
    else:
        lock, step = embeddings.LOCK, embeddings.embed_step
    if token is None:
        token = embeddings.acquire_lock(lock)
        if token is None:
            return  # another pass (or `flask ai embed`) is running
    elif not embeddings.renew_lock(token, lock):
        return  # stalled past the lock's lifetime; another pass has taken over
    # A pass queued before the feature was switched off stops here
    next_id = step(after_id) if cfg.AI_ENABLED else None
    if next_id is None:
        embeddings.release_lock(token, lock)
    else:
        self.apply_async((next_id, token, documents, actors))


@worker_ready.connect
def load_embedding_model_on_startup(sender, **kwargs):
    """Load the model when the `ai` worker starts, so the first search does not wait for it."""
    if cfg.AI_ENABLED and "ai" in sender.app.amqp.queues.consume_from:
        embed_query.apply_async(("warm up",), expires=120)
