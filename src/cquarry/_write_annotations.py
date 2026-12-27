"""Opt-in writes for Calibre's native annotation and dirtied tables."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from cquarry._write_tx import _reject_boolean_numbers
from cquarry.annotations import (
    _ANNOTATION_ID_FIELDS,
    _annotation_datetime,
    _clean_annotation,
    validate_annotation_collection,
)


class _AnnotationWritesMixin:
    def _queue_annotations(self, book_id: int) -> None:
        if self._table_exists("annotations_dirtied"):
            self.conn.execute(
                "INSERT OR IGNORE INTO annotations_dirtied (book) VALUES (?)",
                (book_id,),
            )

    def merge_annotations(
        self,
        book_id: int,
        fmt: str,
        annotations_or_collection: Iterable[dict[str, Any]] | dict[str, Any],
        *,
        user_type: str = "local",
        user: str = "viewer",
    ) -> dict[str, int]:
        """Import live bookmarks/highlights. Newer timestamps win per identity."""
        fmt = fmt.strip().upper()
        if (
            user_type not in ("local", "web")
            or not isinstance(user, str)
            or not user.strip()
            or (user_type == "local" and user != "viewer")
        ):
            raise ValueError("Invalid annotation user")
        if isinstance(annotations_or_collection, dict):
            annotations, skipped = validate_annotation_collection(
                annotations_or_collection, fmt
            )
        else:
            annotations = [_clean_annotation(raw) for raw in annotations_or_collection]
            skipped = 0
        return self._merge_annotation_rows(
            book_id, fmt, user_type, user, annotations, skipped
        )

    def _merge_annotation_rows(
        self,
        book_id: int,
        fmt: str,
        user_type: str,
        user: str,
        annotations: list[dict[str, Any]],
        skipped: int = 0,
    ) -> dict[str, int]:
        pending = {}
        for annotation in annotations:
            kind = annotation["type"]
            identity = annotation[_ANNOTATION_ID_FIELDS[kind]]
            stamp = _annotation_datetime(annotation["timestamp"])
            key = (kind, identity)
            if key not in pending or stamp > pending[key][0]:
                pending[key] = stamp, annotation

        imported = 0
        with self._write_tx():
            self._require_book(book_id)
            if not self._table_exists("annotations"):
                raise ValueError("Library schema has no annotations table")
            if not self.conn.execute(
                "SELECT 1 FROM data WHERE book = ? AND UPPER(format) = ?",
                (book_id, fmt),
            ).fetchone():
                raise ValueError(f"Book {book_id} has no {fmt} format")
            existing = {
                (row["annot_type"], row["annot_id"]): row
                for row in self.conn.execute(
                    "SELECT id, timestamp, annot_type, annot_id FROM annotations "
                    "WHERE book = ? AND UPPER(format) = ? AND user_type = ? AND user = ?",
                    (book_id, fmt, user_type, user),
                )
            }
            for (kind, identity), (stamp, annotation) in pending.items():
                row = existing.get((kind, identity))
                epoch = stamp.timestamp()
                if row is not None and epoch <= float(row["timestamp"]):
                    continue
                if annotation.get("removed"):
                    text = ""
                elif kind == "bookmark":
                    text = identity
                else:
                    text = annotation.get("highlighted_text", "")
                    if notes := annotation.get("notes"):
                        text += "\n\x1f\n" + notes
                text = unicodedata.normalize("NFC", text)
                payload = json.dumps(annotation, ensure_ascii=False)
                if row is None:
                    self.conn.execute(
                        "INSERT INTO annotations (book, format, user_type, user, timestamp, "
                        "annot_id, annot_type, annot_data, searchable_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            book_id,
                            fmt,
                            user_type,
                            user,
                            epoch,
                            identity,
                            kind,
                            payload,
                            text,
                        ),
                    )
                else:
                    self.conn.execute(
                        "UPDATE annotations SET timestamp = ?, annot_data = ?, searchable_text = ? WHERE id = ?",
                        (epoch, payload, text, row["id"]),
                    )
                imported += 1
            if imported:
                self._queue_annotations(book_id)
        return {
            "imported": imported,
            "unchanged": len(annotations) - imported,
            "skipped": skipped,
        }

    def delete_annotations(self, annot_ids: Iterable[int]) -> int:
        """Tombstone existing active annotations and clear their indexed text."""
        requested = list(annot_ids)
        for annot_id in requested:
            _reject_boolean_numbers(annot_id=annot_id)
        ids = sorted(set(requested))
        if not ids:
            return 0
        with self._write_tx():
            if not self._table_exists("annotations"):
                raise ValueError("Library schema has no annotations table")
            changed = 0
            books = set()
            now = datetime.now(UTC)
            for annotation_id in ids:
                row = self.conn.execute(
                    "SELECT book, annot_id, annot_type, annot_data, timestamp FROM annotations WHERE id = ?",
                    (annotation_id,),
                ).fetchone()
                if row is None:
                    continue
                try:
                    current = json.loads(row["annot_data"])
                except ValueError, TypeError:
                    current = None
                if isinstance(current, dict) and current.get("removed"):
                    continue
                kind = row["annot_type"]
                identity_field = _ANNOTATION_ID_FIELDS.get(kind)
                if identity_field is None:
                    raise ValueError(f"Unsupported annotation type: {kind!r}")
                stamp = max(now, datetime.fromtimestamp(float(row["timestamp"]), UTC))
                payload = {
                    "type": kind,
                    identity_field: row["annot_id"],
                    "timestamp": stamp.isoformat(),
                    "removed": True,
                }
                self.conn.execute(
                    "UPDATE annotations SET annot_data = ?, timestamp = ?, searchable_text = '' WHERE id = ?",
                    (json.dumps(payload), stamp.timestamp(), annotation_id),
                )
                books.add(row["book"])
                changed += 1
            for book_id in books:
                self._queue_annotations(book_id)
            return changed
