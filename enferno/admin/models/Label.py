import json
from tempfile import NamedTemporaryFile
from typing import Any, Optional

import pandas as pd
import werkzeug
from sqlalchemy import text

import enferno.utils.typing as t
from enferno.extensions import db
from enferno.utils.base import BaseMixin
from enferno.utils.date_helper import DateHelper
from enferno.utils.logging_utils import get_logger

logger = get_logger()


class Label(db.Model, BaseMixin):
    """
    SQL Alchemy model for labels
    """

    __table_args__ = (
        db.CheckConstraint("parent_label_id != id", name="label_no_self_parent"),
        db.UniqueConstraint("title", "parent_label_id", name="label_unique_sibling_title"),
        {"extend_existing": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String, index=True)
    title_ar = db.Column(db.String, index=True)
    comments = db.Column(db.String)
    comments_ar = db.Column(db.String)
    order = db.Column(db.Integer)
    verified = db.Column(db.Boolean, default=False)
    for_bulletin = db.Column(db.Boolean, default=False)
    for_actor = db.Column(db.Boolean, default=False)
    for_incident = db.Column(db.Boolean, default=False)
    for_offline = db.Column(db.Boolean, default=False)

    parent_label_id = db.Column(db.Integer, db.ForeignKey("label.id"), index=True, nullable=True)
    parent = db.relationship("Label", remote_side=id, backref="sub_label")

    def _build_path(self, translated: bool = False) -> str:
        """Walk up parent chain, return 'Grandparent > Parent' (excludes self).

        With translated=True, use each ancestor's Arabic title, falling back to the
        English title per level for ancestors that have no translation yet.
        """
        parts = []
        current = self.parent
        seen = set()
        while current and current.id not in seen:
            seen.add(current.id)
            title = (current.title_ar or current.title) if translated else current.title
            parts.append(title)
            current = current.parent
        parts.reverse()
        return " > ".join(parts) if parts else ""

    def _is_valid_parent(self, parent_id) -> bool:
        """Check that setting parent_id won't create a cycle."""
        if parent_id is None:
            return True
        if parent_id == self.id:
            return False
        # Walk down from self's children to see if parent_id is a descendant
        visited = set()
        queue = [c.id for c in self.sub_label]
        while queue:
            cid = queue.pop()
            if cid == parent_id:
                return False
            if cid in visited:
                continue
            visited.add(cid)
            child = db.session.get(Label, cid)
            if child:
                queue.extend(c.id for c in child.sub_label)
        return True

    @staticmethod
    def build_tree(verified=None):
        """Build nested tree structure using raw SQL for performance."""
        query = "SELECT id, title, parent_label_id, verified, for_bulletin, for_actor, for_incident, for_offline, title_ar, comments, comments_ar FROM label"
        conditions = []
        if verified is True:
            conditions.append("verified = true")
        elif verified is False:
            conditions.append("(verified = false OR verified IS NULL)")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY title"

        with db.engine.connect() as conn:
            rows = conn.execute(text(query)).fetchall()

        nodes = {}
        for r in rows:
            nodes[r[0]] = {
                "id": r[0],
                "title": r[1],
                "parent_label_id": r[2],
                "verified": r[3],
                "for_bulletin": r[4],
                "for_actor": r[5],
                "for_incident": r[6],
                "for_offline": r[7],
                "title_ar": r[8],
                "comments": r[9],
                "comments_ar": r[10],
                "children": [],
            }

        roots = []
        for node in nodes.values():
            pid = node["parent_label_id"]
            if pid and pid in nodes:
                p = nodes[pid]
                node["parent"] = {
                    "id": pid,
                    "title": p["title"],
                    "for_bulletin": p["for_bulletin"],
                    "for_actor": p["for_actor"],
                    "for_incident": p["for_incident"],
                    "for_offline": p["for_offline"],
                }
                nodes[pid]["children"].append(node)
            else:
                node["parent"] = None
                roots.append(node)

        # Remove empty children arrays so leaves don't show expand arrows
        def strip_empty_children(items):
            for item in items:
                if item["children"]:
                    strip_empty_children(item["children"])
                else:
                    del item["children"]

        strip_empty_children(roots)
        return roots

    # custom serialization method
    def to_dict(self, mode: str = "1") -> dict[str, Any]:
        """
        Return a dictionary representation of the label.

        Args:
            - mode: the serialization mode. Default is "1". If "2" is passed, a compact
            representation of the label is returned.

        Returns:
            - dictionary representation of the label.
        """
        if mode == "2":
            return self.to_mode2()
        return {
            "id": self.id,
            "title": self.title,
            "title_ar": self.title_ar if self.title_ar else None,
            "path": self._build_path(),
            "path_ar": self._build_path(translated=True),
            "comments": self.comments if self.comments else None,
            "comments_ar": self.comments_ar if self.comments_ar else None,
            "order": self.order,
            "verified": self.verified,
            "for_bulletin": self.for_bulletin,
            "for_actor": self.for_actor,
            "for_incident": self.for_incident,
            "for_offline": self.for_offline,
            "parent": (
                {
                    "id": self.parent.id,
                    "title": self.parent.title,
                    "for_bulletin": self.parent.for_bulletin,
                    "for_actor": self.parent.for_actor,
                    "for_incident": self.parent.for_incident,
                    "for_offline": self.parent.for_offline,
                }
                if self.parent
                else None
            ),
            "updated_at": (
                DateHelper.serialize_datetime(self.updated_at) if self.updated_at else None
            ),
        }

    def to_mode2(self) -> dict[str, Any]:
        """Compact serialization with path for hierarchy display."""
        return {
            "id": self.id,
            "title": self.title,
            "title_ar": self.title_ar,
            "path": self._build_path(),
            "path_ar": self._build_path(translated=True),
            "verified": self.verified,
            "for_bulletin": self.for_bulletin,
            "for_actor": self.for_actor,
            "for_incident": self.for_incident,
            "for_offline": self.for_offline,
        }

    def to_json(self) -> str:
        """Return a JSON representation of the label."""
        return json.dumps(self.to_dict())

    def __repr__(self) -> str:
        return "<Label {} {}>".format(self.id, self.title)

    @staticmethod
    def find_by_ids(ids: list[t.id]) -> list[dict[str, Any]]:
        """
        finds all items and subitems of a given list of ids, using raw sql query instead of the orm.

        Args:
            - ids: list of ids to search for.

        Returns:
            - matching records
        """
        if not ids:
            return []
        qstr = tuple(ids)

        query = """
                  with recursive lcte (id, parent_label_id, title) as (
                  select id, parent_label_id, title from label where id in :qstr union all 
                  select x.id, x.parent_label_id, x.title from lcte c, label x where x.parent_label_id = c.id)
                  select * from lcte;
                  """
        with db.engine.connect() as connection:
            result = connection.execute(text(query), {"qstr": qstr})
            return [{"id": x[0], "title": x[2]} for x in result]

    @staticmethod
    def get_children(labels: list, depth: int = 3) -> list:
        """
        Get the children of the given labels up to a specified depth.

        Args:
            - labels: list of labels to retrieve children for.
            - depth: the depth of the search.

        Returns:
            - list of children labels.
        """
        all = []
        targets = labels
        while depth != 0:
            children = Label.get_direct_children(targets)
            all += children
            targets = children
            depth -= 1
        return all

    @staticmethod
    def get_direct_children(labels: list) -> list:
        """
        Get the direct children of the given labels.

        Args:
            - labels: list of labels to retrieve children for.

        Returns:
            - list of children labels.
        """
        children = []
        for label in labels:
            children += label.sub_label
        return children

    @staticmethod
    def find_by_title(title: str) -> Optional["Label"]:
        """
        Find a label by its title.

        Args:
            - title: the title of the label.

        Returns:
            - the label object.
        """
        ar = Label.query.filter(Label.title_ar.ilike(title)).first()
        if ar:
            return ar
        else:
            return Label.query.filter(Label.title.ilike(title)).first()

    def from_json(self, json: dict[str, Any]) -> "Label":
        """Create/update a label from a json dictionary."""
        self.title = json["title"]
        self.title_ar = json.get("title_ar", "")
        self.comments = json.get("comments", "")
        self.comments_ar = json.get("comments_ar", "")

        # Handle parent assignment
        parent_info = json.get("parent")
        if parent_info and "id" in parent_info:
            parent_id = parent_info["id"]
            if self._is_valid_parent(parent_id):
                p_label = db.session.get(Label, parent_id)
                if p_label:
                    self.parent_label_id = p_label.id
                else:
                    self.parent_label_id = None
            else:
                self.parent_label_id = None
        else:
            self.parent_label_id = None

        self.verified = json.get("verified", False)
        self.for_bulletin = json.get("for_bulletin", False)
        self.for_actor = json.get("for_actor", False)
        self.for_incident = json.get("for_incident", False)
        self.for_offline = json.get("for_offline", False)
        return self

    CSV_BOOL_COLUMNS = (
        "verified",
        "for_bulletin",
        "for_actor",
        "for_incident",
        "for_offline",
        "deleted",
    )
    CSV_TEXT_COLUMNS = ("title", "title_ar", "comments", "comments_ar")
    CSV_COLUMNS = (
        "id",
        "title",
        "title_ar",
        "comments",
        "comments_ar",
        "order",
        *CSV_BOOL_COLUMNS,
        "parent_label_id",
        "created_at",
        "updated_at",
    )

    # import csv data into db
    @staticmethod
    def import_csv(file_storage: werkzeug.datastructures.FileStorage) -> str:
        """
        Imports Label data from a CSV file.

        Args:
            - file_storage: the file storage object containing the CSV data.

        Returns:
            - empty string on success.
        """
        tmp = NamedTemporaryFile().name
        file_storage.save(tmp)
        # only empty cells are missing: keep titles like "NA" or "007" as written
        df = pd.read_csv(
            tmp,
            keep_default_na=False,
            na_values=[""],
            dtype={
                **{c: str for c in Label.CSV_TEXT_COLUMNS},
                **{c: "boolean" for c in Label.CSV_BOOL_COLUMNS},
            },
        )

        unknown = set(df.columns) - set(Label.CSV_COLUMNS)
        if unknown:
            raise ValueError(
                f"Unknown column(s): {', '.join(sorted(unknown))}. "
                f"Allowed columns: {', '.join(Label.CSV_COLUMNS)}"
            )
        if "title" not in df.columns:
            raise ValueError("Missing required column: title")
        if df.empty:
            raise ValueError("The CSV file has no rows")
        # mixing explicit and generated ids could collide with the sequence
        if "id" in df.columns and df["id"].isna().any():
            raise ValueError("Fill in id on every row, or leave the id column out")
        if "id" not in df.columns and df.get("parent_label_id", pd.Series()).notna().any():
            raise ValueError("Rows with a parent_label_id need an id column")

        df = df.astype(object).where(df.notna(), None)

        # insert without parents first so rows can reference later rows;
        # blank cells are left out so the column defaults apply
        records = df.to_dict(orient="records")
        db.session.bulk_insert_mappings(
            Label,
            [
                {k: v for k, v in r.items() if k != "parent_label_id" and v is not None}
                for r in records
            ],
        )
        if "parent_label_id" in df.columns:
            db.session.bulk_update_mappings(
                Label,
                [
                    {"id": r["id"], "parent_label_id": r["parent_label_id"]}
                    for r in records
                    if r["parent_label_id"] is not None
                ],
            )
        db.session.commit()

        # reset id sequence counter
        max_id = db.session.execute(text("select max(id)+1 from label")).scalar()
        db.session.execute(text("alter sequence label_id_seq restart with :m"), {"m": max_id})
        db.session.commit()
        return ""
