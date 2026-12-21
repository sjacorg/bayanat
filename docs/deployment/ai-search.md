# AI Search

AI search lets users find bulletins and actors by describing what they are looking for,
in Arabic or English, instead of guessing the exact words a record uses. The
[user guide](/guide/search#ai-search) covers how it behaves for users. This page
is for the person who runs the server.

It is off by default. A server that never enables it gets no new packages, no
new service and no change in behaviour.

## How it works

- A language model (BAAI/bge-m3) turns the title and description of every
  bulletin into a list of numbers called an embedding. Records with similar
  meaning get similar embeddings.
- Actors are embedded the same way, from their names and the descriptions
  of their profiles.
- Where OCR is in use, the text read from the documents attached to bulletins
  is embedded as well, in pieces, so a bulletin can be found through what its
  documents say. The first eight pieces of a document are covered, about
  2,000 words.
- The model runs on your own server, on the CPU. Record text and search queries
  stay on the server. The only outside contact is the one-time download of the
  packages and the model during setup.
- Embeddings are stored in PostgreSQL, in their own tables, using the pgvector
  extension. Existing records are never changed.
- A separate service, `bayanat-ai`, holds the model and answers search queries.
  The web application never loads the model.
- Results respect access roles exactly as the rest of Bayanat does, and every
  search is written to the activity log.

## Requirements

- Bayanat installed with the `bayanat` installer, on the hardened layout
  (`sudo bayanat status` shows `Layout: hardened`).
- The setup wizard finished, so the server has a saved configuration.
- 8 GB of memory. The AI service uses about 1.5 GB and is capped at 4 GB.
- 15 GB of free disk for the packages (about 5.5 GB) and the model (about
  4.5 GB).
- Room in the database for the embeddings: about 12 GB for every million
  bulletins or actors.
- Internet access during setup to your Ubuntu package mirror, to PyPI and to
  `huggingface.co`, which hosts the model.

No GPU is needed.

## Enabling

```bash
sudo bayanat ai enable
```

The command does everything, in this order:

1. Installs the pgvector package for your PostgreSQL version and creates the
   extension in the `bayanat` database.
2. Installs the search packages into the current release.
3. Creates the embeddings table and downloads the model to
   `/opt/bayanat/shared/models`.
4. Installs and starts the `bayanat-ai` service, then asks it to embed a test
   sentence.
5. Sets `AI_ENABLED` in the configuration, restarts the Bayanat services and
   tests the AI service once more.

Steps 1 to 4 only add things. If any of them fails, the command stops and
Bayanat keeps running as before with AI search off. The web application is
restarted once, in step 5, which interrupts users for a few seconds. If step 5
fails, the command switches AI search off again and restarts Bayanat without
it.

If PostgreSQL runs on another host, step 1 is skipped. Install pgvector on that
host and run `CREATE EXTENSION vector;` in the Bayanat database there first.

On test servers with 4 shared CPU cores and 8 GB of memory the command took
between two and five minutes.

It is safe to run again. A second run skips whatever is already in place.

## The first embedding run

Nothing else has to be started. Within 10 minutes of enabling, Bayanat begins
embedding the archive in the background, and it keeps going until every
bulletin is done.

AI search works during that time. It finds records by meaning among the
bulletins embedded so far and by word match among all of them, so results get
better as the run goes on.

Check progress with:

```bash
sudo bayanat ai status
```

```
AI worker: active
300 of 300 bulletins embedded
120 of 120 documents embedded
80 of 80 actors embedded
```

Expect roughly 5 to 7 bulletins per second on a 4-core server. That is about
half an hour for 10,000 bulletins, five hours for 100,000 and two days for a
million. Documents are embedded by a second background pass at roughly one
per second, and actors by a third. The run survives restarts and continues where it stopped.

After the first run, new and edited bulletins and actors are picked up by the same
background pass every 10 minutes. A bulletin is found by its words at once and
by its meaning within about 10 minutes.

## Updates

`sudo bayanat update` keeps AI search working. The updater installs the search
packages for each new release and restarts the `bayanat-ai` service together
with the other services.

If a release changes the service files, the updater says so and
`sudo bayanat status` shows `Units: out of date`. As for the other services,
apply them with `sudo bayanat harden --force`.

## Snapshots and restore

Embeddings live in the database, so the snapshot that `bayanat update` takes
includes them and grows by the size of the embeddings table.

A snapshot taken before AI search was enabled does not contain that table.
After restoring one, run `sudo bayanat ai enable` again. It recreates the
table, and the background run embeds the archive again.

## Disabling

```bash
sudo bayanat ai disable
```

This switches AI search off for users and stops the `bayanat-ai` service. The
embeddings, the model and the packages stay on the server, so enabling again
needs no download and no new embedding run.

To free the database space as well, drop the embeddings tables after disabling.
On a default install:

```bash
sudo -u postgres psql bayanat -c 'DROP TABLE IF EXISTS bulletin_embedding, document_embedding, actor_embedding'
```

`sudo bayanat ai status` then reports that the table does not exist. Enabling
again recreates them and embeds the archive from the start.

## Troubleshooting

**Users see "Search by meaning is not available right now".** The AI service
did not answer within 10 seconds. Check it:

```bash
sudo systemctl status bayanat-ai
sudo journalctl -u bayanat-ai -n 50
```

**`bayanat ai enable` stops with a message.** Each message names what is
missing: memory, disk space, the setup wizard, or the pgvector package. Fix
that and run the command again.

**The number in `bayanat ai status` does not move.** Embedding only runs while
both `bayanat-celery` and `bayanat-ai` are active. `sudo bayanat status` lists
them.

## Manual and Docker deployments

`bayanat ai enable` is part of the installer, so it is available only on servers
installed with it. On a manual deployment the same steps are:

1. Install pgvector for your PostgreSQL version and run
   `CREATE EXTENSION vector;` in the Bayanat database as a superuser.
2. `uv sync --extra search`
3. `flask ai setup`
4. Run a worker for the `ai` queue next to your existing Celery worker:
   `celery -A enferno.tasks worker -Q ai -c 1`
5. Set `"AI_ENABLED": true` in `config.json` and restart the application and
   the Celery workers.

Keep `--extra search` in every later `uv sync`, or the search packages are
removed again.

The Docker Compose stack does not include AI search.
