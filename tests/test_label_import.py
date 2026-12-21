import io

import pytest

from enferno.admin.models import Label

URL = "/admin/api/label/import/"
HEADER = "id,title,title_ar,comments,comments_ar,order,verified,for_bulletin,for_actor,for_incident,for_offline,parent_label_id"


def _post(client, body):
    return client.post(
        URL,
        content_type="multipart/form-data",
        data={"csv": (io.BytesIO(body.encode()), "labels.csv")},
        headers={"Accept": "application/json"},
    )


def test_import_with_blank_cells_and_parent(admin_client, session):
    body = f"{HEADER}\n99990,NA,,,,,true,1,,,,\n99991,ImportChild,طفل,,,2,,,True,0,,99990\n"
    resp = _post(admin_client, body)
    assert resp.status_code == 200, resp.text

    parent, child = session.get(Label, 99990), session.get(Label, 99991)
    assert parent.title == "NA" and parent.title_ar is None and parent.order is None
    assert parent.verified is True and parent.for_bulletin is True and parent.for_actor is False
    assert child.for_actor is True and child.for_incident is False
    assert child.parent_label_id == 99990 and child.title_ar == "طفل" and child.order == 2


@pytest.mark.parametrize(
    "body,message",
    [
        ("id,title,label_type\n99992,X,y\n", "Unknown column(s): label_type"),
        ("id,title_ar\n99992,X\n", "Missing required column: title"),
        ("title,parent_label_id\nX,1\n", "need an id column"),
        ("id,title\n99993,P\n,X\n", "Fill in id on every row"),
        ("id,title\n", "no rows"),
    ],
)
def test_import_rejects_bad_header(admin_client, session, body, message):
    before = session.query(Label).count()
    resp = _post(admin_client, body)
    assert resp.status_code == 400
    assert message in resp.text
    assert session.query(Label).count() == before
