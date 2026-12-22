"""An export holds what its requester could open, related records included."""

import re
from unittest.mock import MagicMock, patch
from urllib.parse import urljoin

import pytest
from flask import current_app, g

from enferno.admin.models import ActorProfile, Atoa, Atob, Itoa, Media
from enferno.export.models import Export
from enferno.tasks import exports
from tests.factories import (  # noqa: F401
    ActorFactory,
    BulletinFactory,
    IncidentFactory,
    restrict_to_roles,
)


@pytest.fixture
def export_text(session, users, create_test_role, restrict_to_roles, tmp_path):  # noqa: F811
    """Export one open actor related to restricted records; return the text of the file."""
    opened = ActorFactory(name="Open name")
    secrets = [
        ActorFactory(name="Hidden actor"),
        BulletinFactory(title="Hidden bulletin"),
        IncidentFactory(title="Hidden incident"),
    ]
    session.add_all([opened, *secrets])
    session.commit()
    actor, bulletin, incident = secrets
    session.add_all(
        [
            ActorProfile(actor_id=opened.id, mode=1),
            Media(
                actor_id=opened.id,
                title="Hidden media",
                media_file="Hidden media.pdf",
                media_file_type="application/pdf",
                etag="Hidden media",
            ),
            Atoa(actor_id=opened.id, related_actor_id=actor.id, comment="Hidden comment"),
            Atob(actor_id=opened.id, bulletin_id=bulletin.id, comment="Hidden comment"),
            Itoa(actor_id=opened.id, incident_id=incident.id, comment="Hidden comment"),
        ]
    )
    session.commit()
    for secret in secrets:
        restrict_to_roles(secret, ["TestRole"])

    opened_id = opened.id

    def run(requester, file_format):
        request = Export(
            requester_id=requester.id, table="actor", items=[opened_id], file_format=file_format
        )
        session.add(request)
        session.commit()
        pages = []
        with (
            patch.object(Export, "export_dir", tmp_path),
            patch.object(exports.time, "sleep"),
            patch("weasyprint.HTML", lambda string, **_: pages.append(string) or _Page()),
        ):
            task = {
                "json": exports.generate_json_file,
                "csv": exports.generate_csv_file,
                "pdf": exports.generate_pdf_files,
            }[file_format]
            request_id = request.id
            assert task.run(request_id) == request_id
        # The task closed the session: take the users back for the rest of the test
        session.add_all([*users[:3], *users[3].values()])
        if file_format == "pdf":
            return pages[0]
        folder = session.get(Export, request_id).file_id
        return (tmp_path / folder / f"export.{file_format}").read_text()

    class _Page:
        def write_pdf(self, output):
            pass

    with patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": False}):
        yield run


@pytest.mark.parametrize("file_format", ["json", "csv", "pdf"])
def test_export_leaves_out_what_the_requester_cannot_open(users, export_text, file_format):
    admin, da_user, _, _ = users
    text = export_text(da_user, file_format)
    assert "Open name" in text
    assert "Hidden" not in text
    assert "_login_user" not in g  # the worker is nobody again afterwards

    text = export_text(admin, file_format)
    assert all(f"Hidden {kind}" in text for kind in ("actor", "bulletin", "incident", "media"))


def test_exports_started_together_get_their_own_folder(tmp_path):
    with patch.object(Export, "export_dir", tmp_path):
        assert len({Export.generate_export_dir() for _ in range(5)}) == 5


def test_media_files_follow_the_media_permission(session, users, tmp_path):
    actor = ActorFactory()
    session.add(actor)
    session.commit()
    stored = tmp_path / "stored"
    stored.mkdir()
    (stored / "scan.pdf").write_text("scan")
    media = Media(actor_id=actor.id, media_file="scan.pdf", media_file_type="pdf", etag="scan")
    requests = [
        Export(
            requester_id=user.id,
            table="actor",
            items=[actor.id],
            file_format="json",
            include_media=True,
            file_id=user.username,
        )
        for user in users[:2]
    ]
    session.add_all([media, *requests])
    session.commit()
    ids = [request.id for request in requests]
    for name in ("TestAdmin", "TestDA"):
        (tmp_path / name).mkdir()
    with (
        patch.object(Export, "export_dir", tmp_path),
        patch.object(Media, "media_dir", stored),
        patch.object(exports.cfg, "FILESYSTEM_LOCAL", True),
        patch.dict(current_app.config, {"ACCESS_CONTROL_RESTRICTIVE": False}),
        patch.object(session, "remove"),
    ):
        assert [exports.generate_export_media.run(id) for id in ids] == ids
    assert (tmp_path / "TestAdmin" / "scan.pdf").exists()
    assert not (tmp_path / "TestDA" / "scan.pdf").exists()


def test_failed_step_and_missing_requester_stop_the_export(session):
    assert exports.generate_export_media.run(False) is False
    assert exports.generate_json_file.run(0) is False
    orphan = Export(table="actor", items=[], file_format="json")
    session.add(orphan)
    session.commit()
    assert exports.generate_json_file.run(orphan.id) is False
    assert orphan.status == "Failed"


@pytest.mark.parametrize("factory", [ActorFactory, BulletinFactory, IncidentFactory])
def test_pdf_loads_its_stylesheet_and_logo_from_disk(session, factory):
    from enferno.utils.pdf_utils import PDFUtil, _safe_url_fetcher

    record = factory()
    session.add(record)
    session.commit()
    pages = []
    with patch("weasyprint.HTML", lambda string, **_: pages.append(string) or MagicMock()):
        PDFUtil(record).generate_pdf("unused.pdf")
    assets = re.findall(r'(?:href|src)="([^"]*/static/[^"]*)"', pages[0])
    assert len(assets) == 2
    for url in assets:
        assert url.startswith("file://")
        assert _safe_url_fetcher().fetch(url)
    # the stylesheet's own fonts have to resolve from disk too
    stylesheet = assets[0]
    with open(stylesheet.removeprefix("file://")) as css:
        fonts = re.findall(r"url\('([^']+)'\)", css.read())
    assert fonts
    for font in fonts:
        assert _safe_url_fetcher().fetch(urljoin(stylesheet, font))
