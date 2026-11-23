"""Domain logic on top of SQLite.

Every mutating operation takes an exclusive transaction, so version numbers are
assigned exactly once and a publication is either fully recorded or not at all.

Terminology used throughout:

``source reel``   原片
``film``          成片
``subtitle doc``  已审台词的某个版本
``edit table``    剪辑表的某个版本
``delivery``      一次交付：锁定某个剪辑表版本 + 其引用原片的字幕版本
``publication``   成功交付后冻结下来的成片字幕与待复核片段
"""

from __future__ import annotations

import json
import sqlite3
from typing import Iterable, Sequence

from . import engine
from .engine import EditTableError, Line, Segment
from .errors import Conflict, Invalid, NotFound, Unavailable

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _one(conn: sqlite3.Connection, sql: str, params: Sequence = ()) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def _all(conn: sqlite3.Connection, sql: str, params: Sequence = ()) -> list[dict]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _next_version(conn: sqlite3.Connection, table: str, column: str, value: int) -> int:
    row = conn.execute(
        f"SELECT COALESCE(MAX(version), 0) + 1 AS next FROM {table} WHERE {column} = ?",
        (value,),
    ).fetchone()
    return int(row["next"])


def _segments_from_rows(rows: Iterable[dict]) -> list[Segment]:
    return [
        Segment(
            source_reel_id=row["source_reel_id"],
            source_start_ms=row["source_start_ms"],
            source_end_ms=row["source_end_ms"],
            output_start_ms=row["output_start_ms"],
        )
        for row in rows
    ]


def _lines_from_rows(rows: Iterable[dict]) -> list[Line]:
    return [
        Line(
            number=row["number"],
            start_ms=row["start_ms"],
            end_ms=row["end_ms"],
            text=row["text"],
        )
        for row in rows
    ]


# ---------------------------------------------------------------------------
# source reels and subtitles
# ---------------------------------------------------------------------------


def create_source_reel(conn: sqlite3.Connection, name: str) -> dict:
    name = name.strip()
    if not name:
        raise Invalid("invalid_name", "source reel name must not be blank")
    if conn.execute("SELECT 1 FROM source_reels WHERE name = ?", (name,)).fetchone():
        raise Conflict(
            "source_reel_exists", f"source reel named {name!r} already exists"
        )
    cur = conn.execute("INSERT INTO source_reels (name) VALUES (?)", (name,))
    return get_source_reel(conn, int(cur.lastrowid))


def list_source_reels(conn: sqlite3.Connection) -> list[dict]:
    return _all(
        conn,
        """
        SELECT r.id, r.name, r.created_at,
               (SELECT MAX(d.version) FROM subtitle_documents d
                 WHERE d.source_reel_id = r.id) AS latest_subtitle_version
          FROM source_reels r
         ORDER BY r.id
        """,
    )


def get_source_reel(conn: sqlite3.Connection, reel_id: int) -> dict:
    row = _one(
        conn,
        """
        SELECT r.id, r.name, r.created_at,
               (SELECT MAX(d.version) FROM subtitle_documents d
                 WHERE d.source_reel_id = r.id) AS latest_subtitle_version
          FROM source_reels r WHERE r.id = ?
        """,
        (reel_id,),
    )
    if row is None:
        raise NotFound("source_reel_not_found", f"source reel {reel_id} does not exist")
    return row


def _document_payload(conn: sqlite3.Connection, document: dict) -> dict:
    lines = _all(
        conn,
        """
        SELECT number, start_ms, end_ms, text
          FROM subtitle_lines
         WHERE document_id = ?
         ORDER BY start_ms, end_ms, number
        """,
        (document["id"],),
    )
    return {
        "source_reel_id": document["source_reel_id"],
        "version": document["version"],
        "created_at": document["created_at"],
        "lines": lines,
    }


def create_subtitle_version(
    conn: sqlite3.Connection, reel_id: int, lines: Sequence[dict]
) -> dict:
    """Store a new subtitle version, even if its content is unchanged.

    A re-submission is itself a signal: any delivery that pinned the previous
    version must be returned, because the subtitle editor has re-opened it.
    """

    get_source_reel(conn, reel_id)
    version = _next_version(conn, "subtitle_documents", "source_reel_id", reel_id)
    cur = conn.execute(
        "INSERT INTO subtitle_documents (source_reel_id, version) VALUES (?, ?)",
        (reel_id, version),
    )
    document_id = int(cur.lastrowid)
    conn.executemany(
        """
        INSERT INTO subtitle_lines (document_id, number, start_ms, end_ms, text)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (document_id, line["number"], line["start_ms"], line["end_ms"], line["text"])
            for line in lines
        ],
    )
    document = _one(
        conn,
        "SELECT id, source_reel_id, version, created_at FROM subtitle_documents WHERE id = ?",
        (document_id,),
    )
    assert document is not None
    return _document_payload(conn, document)


def latest_subtitle_version(conn: sqlite3.Connection, reel_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM subtitle_documents WHERE source_reel_id = ?",
        (reel_id,),
    ).fetchone()
    return int(row["v"])


def get_subtitle_document(
    conn: sqlite3.Connection, reel_id: int, version: int | None = None
) -> dict | None:
    get_source_reel(conn, reel_id)
    if version is None:
        version = latest_subtitle_version(conn, reel_id)
        if version == 0:
            return None
    document = _one(
        conn,
        """
        SELECT id, source_reel_id, version, created_at FROM subtitle_documents
         WHERE source_reel_id = ? AND version = ?
        """,
        (reel_id, version),
    )
    if document is None:
        raise NotFound(
            "subtitle_version_not_found",
            f"source reel {reel_id} has no subtitle version {version}",
        )
    return _document_payload(conn, document)


def list_subtitle_versions(conn: sqlite3.Connection, reel_id: int) -> list[dict]:
    get_source_reel(conn, reel_id)
    return _all(
        conn,
        """
        SELECT version, created_at,
               (SELECT COUNT(*) FROM subtitle_lines l WHERE l.document_id = d.id) AS line_count
          FROM subtitle_documents d
         WHERE source_reel_id = ?
         ORDER BY version
        """,
        (reel_id,),
    )


# ---------------------------------------------------------------------------
# films and edit tables
# ---------------------------------------------------------------------------


def create_film(conn: sqlite3.Connection, name: str) -> dict:
    name = name.strip()
    if not name:
        raise Invalid("invalid_name", "film name must not be blank")
    if conn.execute("SELECT 1 FROM films WHERE name = ?", (name,)).fetchone():
        raise Conflict("film_exists", f"film named {name!r} already exists")
    cur = conn.execute("INSERT INTO films (name) VALUES (?)", (name,))
    return get_film(conn, int(cur.lastrowid))


def list_films(conn: sqlite3.Connection) -> list[dict]:
    return _all(
        conn,
        """
        SELECT f.id, f.name, f.created_at,
               (SELECT MAX(t.version) FROM edit_tables t WHERE t.film_id = f.id)
                   AS latest_edit_version,
               (SELECT MAX(p.output_version) FROM publications p WHERE p.film_id = f.id)
                   AS latest_output_version
          FROM films f
         ORDER BY f.id
        """,
    )


def get_film(conn: sqlite3.Connection, film_id: int) -> dict:
    row = _one(
        conn,
        """
        SELECT f.id, f.name, f.created_at,
               (SELECT MAX(t.version) FROM edit_tables t WHERE t.film_id = f.id)
                   AS latest_edit_version,
               (SELECT MAX(p.output_version) FROM publications p WHERE p.film_id = f.id)
                   AS latest_output_version
          FROM films f WHERE f.id = ?
        """,
        (film_id,),
    )
    if row is None:
        raise NotFound("film_not_found", f"film {film_id} does not exist")
    return row


def _edit_table_payload(conn: sqlite3.Connection, table: dict) -> dict:
    segments = _all(
        conn,
        """
        SELECT s.position, s.source_reel_id, r.name AS source_reel_name,
               s.source_start_ms, s.source_end_ms, s.output_start_ms,
               (s.source_end_ms - s.source_start_ms) AS duration_ms
          FROM edit_segments s
          JOIN source_reels r ON r.id = s.source_reel_id
         WHERE s.edit_table_id = ?
         ORDER BY s.position
        """,
        (table["id"],),
    )
    return {
        "film_id": table["film_id"],
        "version": table["version"],
        "created_at": table["created_at"],
        "segments": segments,
    }


def create_edit_table(
    conn: sqlite3.Connection, film_id: int, segments: Sequence[dict]
) -> dict:
    get_film(conn, film_id)

    missing = sorted(
        {
            segment["source_reel_id"]
            for segment in segments
            if conn.execute(
                "SELECT 1 FROM source_reels WHERE id = ?",
                (segment["source_reel_id"],),
            ).fetchone()
            is None
        }
    )
    if missing:
        raise Invalid(
            "unknown_source_reel",
            "edit table references unknown source reels",
            details={"source_reel_ids": missing},
        )

    try:
        ordered = engine.normalize_segments(
            [
                Segment(
                    source_reel_id=segment["source_reel_id"],
                    source_start_ms=segment["source_start_ms"],
                    source_end_ms=segment["source_end_ms"],
                    output_start_ms=segment["output_start_ms"],
                )
                for segment in segments
            ]
        )
    except EditTableError as exc:
        raise Invalid(exc.code, exc.message, details=exc.details) from exc

    version = _next_version(conn, "edit_tables", "film_id", film_id)
    cur = conn.execute(
        "INSERT INTO edit_tables (film_id, version) VALUES (?, ?)",
        (film_id, version),
    )
    table_id = int(cur.lastrowid)
    conn.executemany(
        """
        INSERT INTO edit_segments
            (edit_table_id, position, source_reel_id,
             source_start_ms, source_end_ms, output_start_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                table_id,
                position,
                segment.source_reel_id,
                segment.source_start_ms,
                segment.source_end_ms,
                segment.output_start_ms,
            )
            for position, segment in enumerate(ordered)
        ],
    )
    table = _one(
        conn,
        "SELECT id, film_id, version, created_at FROM edit_tables WHERE id = ?",
        (table_id,),
    )
    assert table is not None
    return _edit_table_payload(conn, table)


def get_edit_table(
    conn: sqlite3.Connection, film_id: int, version: int | None = None
) -> dict | None:
    get_film(conn, film_id)
    if version is None:
        row = conn.execute(
            "SELECT MAX(version) AS v FROM edit_tables WHERE film_id = ?", (film_id,)
        ).fetchone()
        if row is None or row["v"] is None:
            return None
        version = int(row["v"])
    table = _one(
        conn,
        """
        SELECT id, film_id, version, created_at FROM edit_tables
         WHERE film_id = ? AND version = ?
        """,
        (film_id, version),
    )
    if table is None:
        raise NotFound(
            "edit_version_not_found",
            f"film {film_id} has no edit table version {version}",
        )
    return _edit_table_payload(conn, table)


def list_edit_versions(conn: sqlite3.Connection, film_id: int) -> list[dict]:
    get_film(conn, film_id)
    return _all(
        conn,
        """
        SELECT version, created_at,
               (SELECT COUNT(*) FROM edit_segments s WHERE s.edit_table_id = t.id)
                   AS segment_count
          FROM edit_tables t
         WHERE film_id = ?
         ORDER BY version
        """,
        (film_id,),
    )


# ---------------------------------------------------------------------------
# deliveries
# ---------------------------------------------------------------------------


def _pins(conn: sqlite3.Connection, delivery_id: int) -> dict[int, int]:
    rows = _all(
        conn,
        "SELECT source_reel_id, subtitle_version FROM delivery_pins WHERE delivery_id = ?",
        (delivery_id,),
    )
    return {row["source_reel_id"]: row["subtitle_version"] for row in rows}


def _pin_payload(conn: sqlite3.Connection, pins: dict[int, int]) -> list[dict]:
    out = []
    for reel_id in sorted(pins):
        reel = get_source_reel(conn, reel_id)
        out.append(
            {
                "source_reel_id": reel_id,
                "source_reel_name": reel["name"],
                "subtitle_version": pins[reel_id],
            }
        )
    return out


def create_delivery(conn: sqlite3.Connection, film_id: int) -> dict:
    """Freeze the film's current edit table and referenced subtitle versions.

    A delivery is a snapshot of intent: the exact edit table version and the
    exact subtitle version of every source reel that edit table references.
    From here on the snapshot never changes, so if any of those versions is
    replaced before publishing, the delivery must be returned and a new one
    submitted.
    """

    get_film(conn, film_id)

    row = conn.execute(
        "SELECT MAX(version) AS v FROM edit_tables WHERE film_id = ?", (film_id,)
    ).fetchone()
    if row is None or row["v"] is None:
        raise Conflict(
            "no_edit_table",
            f"film {film_id} has no edit table to deliver",
        )
    edit_version = int(row["v"])

    table = _one(
        conn,
        "SELECT id, version FROM edit_tables WHERE film_id = ? AND version = ?",
        (film_id, edit_version),
    )
    assert table is not None

    referenced = [
        row["source_reel_id"]
        for row in conn.execute(
            "SELECT DISTINCT source_reel_id FROM edit_segments WHERE edit_table_id = ? ORDER BY source_reel_id",
            (table["id"],),
        ).fetchall()
    ]

    pins = {
        reel_id: latest_subtitle_version(conn, reel_id) for reel_id in referenced
    }

    cur = conn.execute(
        "INSERT INTO deliveries (film_id, edit_table_id) VALUES (?, ?)",
        (film_id, table["id"]),
    )
    delivery_id = int(cur.lastrowid)
    conn.executemany(
        "INSERT INTO delivery_pins (delivery_id, source_reel_id, subtitle_version) VALUES (?, ?, ?)",
        [(delivery_id, reel_id, pins[reel_id]) for reel_id in sorted(pins)],
    )
    return delivery_detail(conn, delivery_id)


def _delivery_row(conn: sqlite3.Connection, delivery_id: int) -> dict:
    row = _one(
        conn,
        """
        SELECT d.id, d.film_id, f.name AS film_name, d.state, d.edit_table_id,
               d.reject_reason, d.created_at, d.published_at,
               t.version AS edit_table_version
          FROM deliveries d
          JOIN films f ON f.id = d.film_id
          JOIN edit_tables t ON t.id = d.edit_table_id
         WHERE d.id = ?
        """,
        (delivery_id,),
    )
    if row is None:
        raise NotFound("delivery_not_found", f"delivery {delivery_id} does not exist")
    return row


def _staleness(
    conn: sqlite3.Connection, row: dict, pins: dict[int, int]
) -> dict:
    """Compare the delivery's pins with the current versions.

    Only the film's current edit table and the source reels referenced by the
    *pinned* edit table are examined.
    """

    changes: dict = {}

    current_edit = conn.execute(
        "SELECT MAX(version) AS v FROM edit_tables WHERE film_id = ?",
        (row["film_id"],),
    ).fetchone()
    current_edit_version = int(current_edit["v"]) if current_edit["v"] is not None else 0
    if current_edit_version != row["edit_table_version"]:
        changes["edit_table"] = {
            "pinned": row["edit_table_version"],
            "current": current_edit_version,
        }

    sources = []
    for reel_id in sorted(pins):
        current = latest_subtitle_version(conn, reel_id)
        if current != pins[reel_id]:
            sources.append(
                {
                    "source_reel_id": reel_id,
                    "pinned": pins[reel_id],
                    "current": current,
                }
            )
    if sources:
        changes["sources"] = sources

    return changes


def _compute(
    conn: sqlite3.Connection, edit_table_id: int, pins: dict[int, int]
) -> tuple[list[dict], list[dict]]:
    segment_rows = _all(
        conn,
        """
        SELECT source_reel_id, source_start_ms, source_end_ms, output_start_ms
          FROM edit_segments WHERE edit_table_id = ? ORDER BY position
        """,
        (edit_table_id,),
    )
    segments = _segments_from_rows(segment_rows)

    subtitles: dict[int, list[Line]] = {}
    for reel_id, version in pins.items():
        if version == 0:
            continue
        doc = conn.execute(
            """
            SELECT id FROM subtitle_documents
             WHERE source_reel_id = ? AND version = ?
            """,
            (reel_id, version),
        ).fetchone()
        if doc is None:
            continue
        line_rows = _all(
            conn,
            """
            SELECT number, start_ms, end_ms, text FROM subtitle_lines
             WHERE document_id = ? ORDER BY start_ms, end_ms, number
            """,
            (doc["id"],),
        )
        subtitles[reel_id] = _lines_from_rows(line_rows)

    cues, reviews = engine.compute(segments, subtitles)

    names = {
        row["id"]: row["name"]
        for row in conn.execute("SELECT id, name FROM source_reels").fetchall()
    }

    cue_payload = [
        {
            "source_reel_id": cue.source_reel_id,
            "source_reel_name": names.get(cue.source_reel_id),
            "line_number": cue.line_number,
            "text": cue.text,
            "start_ms": cue.start_ms,
            "end_ms": cue.end_ms,
            "source_start_ms": cue.source_start_ms,
            "source_end_ms": cue.source_end_ms,
        }
        for cue in cues
    ]
    review_payload = [
        {
            "source_reel_id": review.source_reel_id,
            "source_reel_name": names.get(review.source_reel_id),
            "line_number": review.line_number,
            "text": review.text,
            "keep_start_ms": review.keep_start_ms,
            "keep_end_ms": review.keep_end_ms,
        }
        for review in reviews
    ]
    return cue_payload, review_payload


def delivery_detail(conn: sqlite3.Connection, delivery_id: int) -> dict:
    row = _delivery_row(conn, delivery_id)
    pins = _pins(conn, delivery_id)
    # A closed delivery is history: only an open one can still drift.
    changes = _staleness(conn, row, pins) if row["state"] == "open" else {}

    publication = _one(
        conn,
        "SELECT id, output_version FROM publications WHERE delivery_id = ?",
        (delivery_id,),
    )

    payload = {
        "id": row["id"],
        "film_id": row["film_id"],
        "film_name": row["film_name"],
        "state": row["state"],
        "edit_table_version": row["edit_table_version"],
        "sources": _pin_payload(conn, pins),
        "created_at": row["created_at"],
        "published_at": row["published_at"],
        "stale": bool(changes),
        "changes": changes,
        "publication_id": publication["id"] if publication else None,
        "output_version": publication["output_version"] if publication else None,
    }
    if row["reject_reason"]:
        try:
            payload["rejection"] = json.loads(row["reject_reason"])
        except json.JSONDecodeError:  # pragma: no cover - defensive
            payload["rejection"] = {"message": row["reject_reason"]}
    return payload


def list_deliveries(conn: sqlite3.Connection, film_id: int) -> list[dict]:
    get_film(conn, film_id)
    rows = _all(
        conn,
        "SELECT id FROM deliveries WHERE film_id = ? ORDER BY id",
        (film_id,),
    )
    return [delivery_detail(conn, row["id"]) for row in rows]


def delivery_preview(conn: sqlite3.Connection, delivery_id: int) -> dict:
    row = _delivery_row(conn, delivery_id)
    pins = _pins(conn, delivery_id)
    changes = _staleness(conn, row, pins)
    cues, reviews = _compute(conn, row["edit_table_id"], pins)
    return {
        "delivery_id": row["id"],
        "film_id": row["film_id"],
        "state": row["state"],
        "edit_table_version": row["edit_table_version"],
        "sources": _pin_payload(conn, pins),
        "stale": bool(changes),
        "changes": changes,
        "subtitles": cues,
        "reviews": reviews,
    }


def publish_delivery(conn: sqlite3.Connection, delivery_id: int) -> tuple[bool, dict]:
    """Publish or reject.  Returns ``(published, payload)``.

    The caller is responsible for turning ``published == False`` into an HTTP
    error after the transaction commits (the rejection must be recorded).
    """

    row = _delivery_row(conn, delivery_id)
    if row["state"] != "open":
        raise Conflict(
            "delivery_not_open",
            f"delivery {delivery_id} is {row['state']}, only open deliveries can be published",
            details={"state": row["state"]},
        )

    pins = _pins(conn, delivery_id)
    changes = _staleness(conn, row, pins)

    if changes:
        rejection = {
            "code": "delivery_stale",
            "message": "edit table or referenced subtitles changed after the delivery was created",
            "delivery_id": delivery_id,
            "changes": changes,
        }
        conn.execute(
            "UPDATE deliveries SET state = 'rejected', reject_reason = ? WHERE id = ?",
            (json.dumps(rejection, ensure_ascii=False), delivery_id),
        )
        return False, rejection

    cues, reviews = _compute(conn, row["edit_table_id"], pins)

    next_output = conn.execute(
        "SELECT COALESCE(MAX(output_version), 0) + 1 AS v FROM publications WHERE film_id = ?",
        (row["film_id"],),
    ).fetchone()["v"]

    cur = conn.execute(
        """
        INSERT INTO publications
            (film_id, delivery_id, output_version, edit_version)
        VALUES (?, ?, ?, ?)
        """,
        (row["film_id"], delivery_id, next_output, row["edit_table_version"]),
    )
    publication_id = int(cur.lastrowid)

    names = {
        r["id"]: r["name"]
        for r in conn.execute("SELECT id, name FROM source_reels").fetchall()
    }
    conn.executemany(
        """
        INSERT INTO publication_sources
            (publication_id, source_reel_id, source_reel_name, subtitle_version)
        VALUES (?, ?, ?, ?)
        """,
        [
            (publication_id, reel_id, names[reel_id], pins[reel_id])
            for reel_id in sorted(pins)
        ],
    )
    conn.executemany(
        """
        INSERT INTO publication_cues
            (publication_id, ordinal, source_reel_id, source_reel_name,
             line_number, text, start_ms, end_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                publication_id,
                ordinal,
                cue["source_reel_id"],
                cue["source_reel_name"],
                cue["line_number"],
                cue["text"],
                cue["start_ms"],
                cue["end_ms"],
            )
            for ordinal, cue in enumerate(cues)
        ],
    )
    conn.executemany(
        """
        INSERT INTO publication_reviews
            (publication_id, ordinal, source_reel_id, source_reel_name,
             line_number, text, keep_start_ms, keep_end_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                publication_id,
                ordinal,
                review["source_reel_id"],
                review["source_reel_name"],
                review["line_number"],
                review["text"],
                review["keep_start_ms"],
                review["keep_end_ms"],
            )
            for ordinal, review in enumerate(reviews)
        ],
    )
    conn.execute(
        """
        UPDATE deliveries
           SET state = 'published',
               published_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
         WHERE id = ?
        """,
        (delivery_id,),
    )
    return True, get_publication(conn, publication_id)


# ---------------------------------------------------------------------------
# publications
# ---------------------------------------------------------------------------


def get_publication(conn: sqlite3.Connection, publication_id: int) -> dict:
    row = _one(
        conn,
        """
        SELECT p.id, p.film_id, f.name AS film_name, p.delivery_id,
               p.output_version, p.edit_version, p.created_at
          FROM publications p
          JOIN films f ON f.id = p.film_id
         WHERE p.id = ?
        """,
        (publication_id,),
    )
    if row is None:
        raise NotFound("publication_not_found", f"publication {publication_id} does not exist")

    sources = _all(
        conn,
        """
        SELECT source_reel_id, source_reel_name, subtitle_version
          FROM publication_sources
         WHERE publication_id = ?
         ORDER BY source_reel_id
        """,
        (publication_id,),
    )
    subtitles = _all(
        conn,
        """
        SELECT source_reel_id, source_reel_name, line_number, text,
               start_ms, end_ms
          FROM publication_cues
         WHERE publication_id = ?
         ORDER BY ordinal
        """,
        (publication_id,),
    )
    reviews = _all(
        conn,
        """
        SELECT source_reel_id, source_reel_name, line_number, text,
               keep_start_ms, keep_end_ms
          FROM publication_reviews
         WHERE publication_id = ?
         ORDER BY ordinal
        """,
        (publication_id,),
    )
    return {
        **row,
        "sources": sources,
        "subtitles": subtitles,
        "reviews": reviews,
    }


def latest_publication(
    conn: sqlite3.Connection, film_id: int, output_version: int | None = None
) -> dict:
    get_film(conn, film_id)
    if output_version is None:
        row = conn.execute(
            "SELECT id FROM publications WHERE film_id = ? ORDER BY output_version DESC LIMIT 1",
            (film_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM publications WHERE film_id = ? AND output_version = ?",
            (film_id, output_version),
        ).fetchone()
    if row is None:
        raise NotFound(
            "no_successful_delivery",
            f"film {film_id} has no successful delivery"
            + ("" if output_version is None else f" with output version {output_version}"),
        )
    return get_publication(conn, row["id"])


def list_publications(conn: sqlite3.Connection, film_id: int) -> list[dict]:
    get_film(conn, film_id)
    rows = _all(
        conn,
        "SELECT id FROM publications WHERE film_id = ? ORDER BY output_version",
        (film_id,),
    )
    return [get_publication(conn, row["id"]) for row in rows]


# ---------------------------------------------------------------------------
# windowed reads
# ---------------------------------------------------------------------------

#: The window index is built once per publication.  Buckets are aligned to the
#: power of two nearest each entry's own span, so every entry is filed in at
#: most two buckets per level and the number of directory rows stays
#: proportional to the number of entries — never to the size of the timecodes
#: or to how long an interval is.
_WINDOW_FINE_BITS = 10
# Level widths double from 2^10 ms up to 2^62 ms.  Any interval that fits in
# a signed 64-bit millisecond timecode spans at most two buckets at whichever
# level is wide enough for it, so the directory never fans out.
_WINDOW_MAX_LEVELS = 53


def _window_levels() -> list[int]:
    return [1 << (_WINDOW_FINE_BITS + level) for level in range(_WINDOW_MAX_LEVELS)]


def _window_buckets(start_ms: int, end_ms: int) -> set[tuple[int, int]]:
    """Return ``(level, bucket)`` cells that together cover ``[start, end)``.

    The entry is filed at the coarsest level whose bucket is at least as wide
    as the entry itself, so a long interval never fans out into many rows.
    """

    span = end_ms - start_ms
    levels = _window_levels()
    level = len(levels) - 1
    for index, width in enumerate(levels):
        if width >= span:
            level = index
            break
    width = levels[level]
    first = start_ms // width
    last = (end_ms - 1) // width
    if last - first >= 2:
        # The interval is wider than the bucket at its own level (only
        # possible above the coarsest level).  Bucket by start instead; the
        # window probe at the coarsest level will still reach it.  This keeps
        # the directory size linear in the number of entries, never in how
        # many buckets a long interval happens to span.
        return {(len(levels) - 1, first * width // levels[-1])}
    return {(level, bucket) for bucket in range(first, last + 1)}


def _window_probes(window_start_ms: int, window_end_ms: int) -> list[tuple[int, int, int]]:
    """Return ``(level, first_bucket, last_bucket)`` ranges to consult.

    An entry is filed at exactly one level, in the buckets it spans there.  Any
    intersecting entry must share one of the window's own buckets at that
    level, so probing every level's covered bucket range catches it.  Expressed
    as a range, a window's probe stays small for small windows and never
    enumerates buckets one by one.
    """

    probes: list[tuple[int, int, int]] = []
    for level, width in enumerate(_window_levels()):
        probes.append(
            (level, window_start_ms // width, (window_end_ms - 1) // width)
        )
    return probes


def _cache_ready(conn: sqlite3.Connection, publication_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM publication_caches WHERE publication_id = ?",
            (publication_id,),
        ).fetchone()
        is not None
    )


def _drop_window_index(conn: sqlite3.Connection, publication_id: int) -> None:
    """Remove an unfinished or superseded index for one publication."""

    conn.execute(
        "DELETE FROM publication_window_buckets WHERE publication_id = ?",
        (publication_id,),
    )
    conn.execute(
        "DELETE FROM publication_window_entries WHERE publication_id = ?",
        (publication_id,),
    )
    conn.execute(
        "DELETE FROM publication_caches WHERE publication_id = ?",
        (publication_id,),
    )


def _prepare_window_index(conn: sqlite3.Connection, publication_id: int) -> None:
    """Build the local window index for one frozen publication, atomically.

    Everything happens in the caller's write transaction: if any step fails,
    the transaction rolls back and neither entries nor the ready marker exist,
    so a later read retries instead of seeing a half-built index.  Entries are
    copied with set operations in SQLite and bucketed in one Python pass over
    them — still one pass over the publication, never one query per window.
    """

    _drop_window_index(conn, publication_id)

    # Stable occurrence ids, positive kind 'cue':
    #   cue:<reel>:<line>:<n>,   n = 1,2,… in finished-film timecode order
    # Review pieces use 'review:<reel>:<line>:<n>' with their own numbering.
    # The id depends only on the frozen publication, never on window bounds or
    # later publications, so the same occurrence carries the same id in every
    # window, and repeated showings of one source line stay distinct.
    conn.execute(
        """
        INSERT INTO publication_window_entries
            (publication_id, kind, ordinal, occurrence,
             occurrence_id, start_ms, end_ms,
             source_reel_id, source_reel_name, line_number, text)
        SELECT publication_id, 'cue', ordinal, occurrence,
               'cue:' || source_reel_id || ':' || line_number || ':' || occurrence,
               start_ms, end_ms,
               source_reel_id, source_reel_name, line_number, text
          FROM (
              SELECT publication_id, ordinal, source_reel_id, source_reel_name,
                     line_number, text, start_ms, end_ms,
                     ROW_NUMBER() OVER (
                         PARTITION BY source_reel_id, line_number
                         ORDER BY start_ms, end_ms, ordinal
                     ) AS occurrence
                FROM publication_cues
               WHERE publication_id = ?
          )
        """,
        (publication_id,),
    )
    conn.execute(
        """
        INSERT INTO publication_window_entries
            (publication_id, kind, ordinal, occurrence,
             occurrence_id, start_ms, end_ms,
             source_reel_id, source_reel_name, line_number, text)
        SELECT publication_id, 'review', ordinal, occurrence,
               'review:' || source_reel_id || ':' || line_number || ':' || occurrence,
               keep_start_ms, keep_end_ms,
               source_reel_id, source_reel_name, line_number, text
          FROM (
              SELECT publication_id, ordinal, source_reel_id, source_reel_name,
                     line_number, text, keep_start_ms, keep_end_ms,
                     ROW_NUMBER() OVER (
                         PARTITION BY source_reel_id, line_number
                         ORDER BY keep_start_ms, keep_end_ms, ordinal
                     ) AS occurrence
                FROM publication_reviews
               WHERE publication_id = ?
          )
        """,
        (publication_id,),
    )

    buckets: set[tuple[int, int, int]] = set()
    long_spans: list[tuple[int, float, int]] = []
    for row in conn.execute(
        """
        SELECT id, start_ms, end_ms
          FROM publication_window_entries
         WHERE publication_id = ?
        """,
        (publication_id,),
    ):
        span = row["end_ms"] - row["start_ms"]
        if span < _window_levels()[-1]:
            for level, bucket in _window_buckets(row["start_ms"], row["end_ms"]):
                buckets.add((level, bucket, row["id"]))
        else:
            # Longer than the coarsest bucket: file it once, under the level
            # at which its start falls.  A window can only meet it in (or
            # after) that bucket, and the window's own coarse bucket then
            # picks it up.
            width = _window_levels()[-1]
            long_spans.append((row["id"], width, row["start_ms"] // width))
    conn.executemany(
        """
        INSERT INTO publication_window_buckets
            (publication_id, level, bucket, entry_id)
        VALUES (?, ?, ?, ?)
        """,
        [(publication_id, level, bucket, entry_id) for level, bucket, entry_id in buckets]
        + [
            (publication_id, len(_window_levels()) - 1, bucket, entry_id)
            for entry_id, _, bucket in long_spans
        ],
    )

    conn.execute(
        "INSERT INTO publication_caches (publication_id) VALUES (?)",
        (publication_id,),
    )


def _ensure_window_index(conn: sqlite3.Connection, publication_id: int) -> None:
    """Make sure the window index exists and is complete.

    Read requests use a short read connection; when the index is missing they
    retry on a dedicated write connection, which serialises concurrent first
    reads.  ``BEGIN IMMEDIATE`` plus the final ``INSERT`` of the ready marker
    guarantees at most one complete build is visible.
    """

    if _cache_ready(conn, publication_id):
        return

    if conn.in_transaction:
        _prepare_window_index(conn, publication_id)
        return

    from . import db  # local import keeps this module importable standalone

    # Use the same database file as the caller, even when a caller passed an
    # explicit path instead of relying on the environment.
    database_path = None
    for row in conn.execute("PRAGMA database_list"):
        if row["name"] == "main" and row["file"]:
            database_path = row["file"]
            break

    try:
        with db.write_conn(database_path) as write_conn:
            if not _cache_ready(write_conn, publication_id):
                _prepare_window_index(write_conn, publication_id)
    except Exception as exc:
        # The write transaction has been rolled back: no entries and no ready
        # marker survive, so no partial window can ever be served.  Surface a
        # retryable service error instead of leaking a broken read.
        raise Unavailable(
            "window_index_unavailable",
            "could not prepare the local window index; no partial window is returned",
            details={"publication_id": publication_id, "reason": str(exc)},
        ) from exc


def _publication_row(conn: sqlite3.Connection, publication_id: int) -> dict:
    row = _one(
        conn,
        """
        SELECT p.id, p.film_id, f.name AS film_name, p.delivery_id,
               p.output_version, p.edit_version, p.created_at
          FROM publications p
          JOIN films f ON f.id = p.film_id
         WHERE p.id = ?
        """,
        (publication_id,),
    )
    if row is None:
        raise NotFound(
            "publication_not_found", f"publication {publication_id} does not exist"
        )
    return row


def publication_for_version(
    conn: sqlite3.Connection, film_id: int, output_version: int | None
) -> dict:
    """Resolve a publication id, honouring ``None`` as "latest".

    The lookup always runs afresh, so a window read pinned to an explicit
    output version keeps returning that version's content even after newer
    publications appear.
    """

    get_film(conn, film_id)
    if output_version is None:
        row = conn.execute(
            "SELECT id FROM publications WHERE film_id = ? "
            "ORDER BY output_version DESC LIMIT 1",
            (film_id,),
        ).fetchone()
        missing_message = f"film {film_id} has no successful delivery"
    else:
        row = conn.execute(
            "SELECT id FROM publications WHERE film_id = ? AND output_version = ?",
            (film_id, output_version),
        ).fetchone()
        missing_message = (
            f"film {film_id} has no successful delivery with output version "
            f"{output_version}"
        )
    if row is None:
        raise NotFound("no_successful_delivery", missing_message)
    return _publication_row(conn, int(row["id"]))


def publication_window(
    conn: sqlite3.Connection,
    publication_id: int,
    window_start_ms: int,
    window_end_ms: int,
) -> dict:
    """Return the frozen publication's cues/reviews clipped to one window.

    Only entries intersecting ``[window_start_ms, window_end_ms)`` are read,
    through the prepared bucket index, so the cost of a small window does not
    grow with the size of the whole publication.  All timecodes in the result
    are rebased so that ``window_start_ms`` becomes zero.
    """

    if window_end_ms <= window_start_ms:
        raise Invalid(
            "invalid_window",
            "window_end_ms must be greater than window_start_ms",
            details={
                "window_start_ms": window_start_ms,
                "window_end_ms": window_end_ms,
            },
        )

    publication = _publication_row(conn, publication_id)
    _ensure_window_index(conn, publication_id)

    probes = _window_probes(window_start_ms, window_end_ms)
    candidate_ids: set[int] = set()
    for level, first, last in probes:
        candidate_ids.update(
            row["entry_id"]
            for row in conn.execute(
                """
                SELECT entry_id
                  FROM publication_window_buckets
                 WHERE publication_id = ? AND level = ?
                   AND bucket BETWEEN ? AND ?
                """,
                (publication_id, level, first, last),
            )
        )

    rows: list[dict] = []
    # Keep the result order independent of bucket probing order: read the
    # clipped candidates back in the publication's own ordinal order.
    ordered_ids = sorted(candidate_ids)
    for start in range(0, len(ordered_ids), 500):
        chunk = ordered_ids[start : start + 500]
        chunk_placeholders = ", ".join("?" for _ in chunk)
        rows.extend(
            _all(
                conn,
                f"""
                SELECT kind, ordinal, occurrence, occurrence_id,
                       source_reel_id, source_reel_name, line_number, text,
                       start_ms, end_ms
                  FROM publication_window_entries
                 WHERE id IN ({chunk_placeholders})
                   AND start_ms < ? AND end_ms > ?
                 ORDER BY kind, start_ms, end_ms, ordinal
                """,
                (*chunk, window_end_ms, window_start_ms),
            )
        )
    rows.sort(key=lambda r: (r["kind"], r["start_ms"], r["end_ms"], r["ordinal"]))

    cues: list[dict] = []
    reviews: list[dict] = []
    for row in rows:
        clipped = engine.clip_to_window(
            row["start_ms"], row["end_ms"], window_start_ms, window_end_ms
        )
        if clipped is None:  # pragma: no cover - bucket probe already excludes
            continue
        clipped_start, clipped_end = clipped
        entry = {
            "occurrence_id": row["occurrence_id"],
            "occurrence": row["occurrence"],
            "source_reel_id": row["source_reel_id"],
            "source_reel_name": row["source_reel_name"],
            "line_number": row["line_number"],
            "text": row["text"],
        }
        if row["kind"] == "cue":
            entry["start_ms"] = clipped_start - window_start_ms
            entry["end_ms"] = clipped_end - window_start_ms
            cues.append(entry)
        else:
            entry["keep_start_ms"] = clipped_start - window_start_ms
            entry["keep_end_ms"] = clipped_end - window_start_ms
            reviews.append(entry)

    return {
        "film_id": publication["film_id"],
        "film_name": publication["film_name"],
        "publication_id": publication["id"],
        "output_version": publication["output_version"],
        "edit_version": publication["edit_version"],
        "published_at": publication["created_at"],
        "window_start_ms": window_start_ms,
        "window_end_ms": window_end_ms,
        "offset_ms": window_start_ms,
        "subtitles": cues,
        "reviews": reviews,
    }


def ensure_window_index(conn: sqlite3.Connection, publication_id: int) -> None:
    """Public hook used by the store tests and by explicit preparation."""

    _publication_row(conn, publication_id)
    _ensure_window_index(conn, publication_id)
