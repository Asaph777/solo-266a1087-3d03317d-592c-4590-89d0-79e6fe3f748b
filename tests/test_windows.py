"""Windowed broadcast reads: clipping, rebasing, stable occurrence ids.

The window is ``[window_start_ms, window_end_ms)``.  Cues and review pieces
that merely intersect it are returned, clipped to it, with the window start
mapped to zero.  Each returned occurrence carries an id that is stable across
windows, so the broadcast side can stitch one occurrence back together when it
straddles a window boundary.
"""

from __future__ import annotations

import os

import pytest

from app import db, store


def make_reel(client, name="reel-a"):
    response = client.post("/source-reels", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def put_subtitles(client, reel_id, lines):
    response = client.post(
        f"/source-reels/{reel_id}/subtitles", json={"lines": lines}
    )
    assert response.status_code == 201, response.text
    return response.json()


def make_film(client, name="film-a"):
    response = client.post("/films", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def put_edit(client, film_id, segments):
    response = client.post(f"/films/{film_id}/edit-tables", json={"segments": segments})
    assert response.status_code == 201, response.text
    return response.json()


def seg(reel, s, e, out):
    return {
        "source_reel_id": reel,
        "source_start_ms": s,
        "source_end_ms": e,
        "output_start_ms": out,
    }


def publish(client, film_id, edit_segments, subtitle_versions=()):
    for reel_id, lines in subtitle_versions:
        put_subtitles(client, reel_id, lines)
    put_edit(client, film_id, edit_segments)
    delivery = client.post(f"/films/{film_id}/deliveries").json()
    response = client.post(f"/deliveries/{delivery['id']}/publish")
    assert response.status_code == 200, response.text
    return response.json()


def window(client, film_id, start, end, version=1):
    response = client.get(
        f"/films/{film_id}/subtitles",
        params={
            "output_version": version,
            "window_start_ms": start,
            "window_end_ms": end,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture()
def simple_film(client):
    """One reel, three whole lines, plus a repeated clip.

    Finished film (ms):  [0,2000) line1 | [2000,4000) line2 | [4000,6000) line1
    """

    reel = make_reel(client)
    lines = [
        {"number": 1, "start_ms": 0, "end_ms": 2_000, "text": "一"},
        {"number": 2, "start_ms": 2_000, "end_ms": 4_000, "text": "二"},
    ]
    film = make_film(client)
    publish(
        client,
        film,
        [
            seg(reel, 0, 2_000, 0),
            seg(reel, 2_000, 4_000, 2_000),
            seg(reel, 0, 2_000, 4_000),
        ],
        [(reel, lines)],
    )
    return reel, film


def test_window_returns_intersecting_entries_clipped_and_rebased(client, simple_film):
    _, film = simple_film

    body = window(client, film, 1_500, 2_500)

    assert body["window_start_ms"] == 1_500
    assert body["window_end_ms"] == 2_500
    assert body["offset_ms"] == 1_500
    assert [
        (c["line_number"], c["start_ms"], c["end_ms"]) for c in body["subtitles"]
    ] == [
        (1, 0, 500),      # original [0,2000) clipped to [1500,2500), rebased
        (2, 500, 1_000),  # original [2000,4000) clipped, rebased
    ]


def test_window_is_half_open_at_both_ends(client, simple_film):
    _, film = simple_film

    # A cue ending exactly at the window start, and one starting exactly at
    # the window end, must not be included.
    at_start = window(client, film, 2_000, 2_000 + 1)
    assert [c["line_number"] for c in at_start["subtitles"]] == [2]

    at_end = window(client, film, 3_999, 4_000)
    assert [(c["line_number"], c["start_ms"], c["end_ms"]) for c in at_end["subtitles"]] == [
        (2, 0, 1)
    ]


def test_empty_window_rejected(client, simple_film):
    _, film = simple_film
    response = client.get(
        f"/films/{film}/subtitles",
        params={
            "output_version": 1,
            "window_start_ms": 1_000,
            "window_end_ms": 1_000,
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_window"


def test_occurrence_straddling_a_boundary_keeps_the_same_id(client, simple_film):
    _, film = simple_film

    left = window(client, film, 0, 1_000)
    right = window(client, film, 1_000, 2_000)

    assert len(left["subtitles"]) == 1 and len(right["subtitles"]) == 1
    assert left["subtitles"][0]["occurrence_id"] == right["subtitles"][0]["occurrence_id"]
    assert (left["subtitles"][0]["start_ms"], left["subtitles"][0]["end_ms"]) == (0, 1_000)
    assert (right["subtitles"][0]["start_ms"], right["subtitles"][0]["end_ms"]) == (0, 1_000)


def test_repeated_source_line_gets_distinct_ids(client, simple_film):
    _, film = simple_film

    body = window(client, film, 0, 6_000)
    ids = [c["occurrence_id"] for c in body["subtitles"] if c["line_number"] == 1]

    assert len(ids) == 2
    assert len(set(ids)) == 2  # same source line, two showings, kept apart
    assert [c["line_number"] for c in body["subtitles"]] == [1, 2, 1]


def test_same_version_and_window_is_repeatable_after_a_newer_publication(client, simple_film):
    reel, film = simple_film

    before = window(client, film, 1_500, 2_500, version=1)
    again = window(client, film, 1_500, 2_500, version=1)
    assert before == again

    publish(
        client,
        film,
        [seg(reel, 0, 2_000, 0)],
        [(reel, [{"number": 1, "start_ms": 0, "end_ms": 2_000, "text": "新版"}])],
    )

    after = window(client, film, 1_500, 2_500, version=1)
    assert after == before  # pinned to output version 1, unaffected by v2
    assert after["output_version"] == 1

    newest = window(client, film, 1_500, 2_500, version=2)
    assert [c["text"] for c in newest["subtitles"]] == ["新版"]


def test_window_defaults_to_latest_publication(client, simple_film):
    _, film = simple_film

    response = client.get(
        f"/films/{film}/subtitles/window",
        params={"window_start_ms": 0, "window_end_ms": 6_000},
    )
    assert response.status_code == 200, response.text
    assert response.json()["output_version"] == 1


def test_review_pieces_are_windowed_like_cues(client):
    reel = make_reel(client, "r")
    film = make_film(client, "f")
    # A line cut in the middle by a gap: the kept part becomes a review piece.
    publish(
        client,
        film,
        [seg(reel, 0, 2_000, 0), seg(reel, 4_000, 6_000, 2_000)],
        [
            (
                reel,
                [{"number": 9, "start_ms": 0, "end_ms": 5_000, "text": "半句"}],
            )
        ],
    )

    body = window(client, film, 1_500, 3_500)
    assert body["subtitles"] == []
    # Review pieces at [0,2000) and [2000,3000), each clipped to the window
    # and rebased.
    assert [
        (r["line_number"], r["keep_start_ms"], r["keep_end_ms"])
        for r in body["reviews"]
    ] == [(9, 0, 500), (9, 500, 1_500)]


def test_publication_id_window_read(client, simple_film):
    _, film = simple_film
    publication = client.get(f"/films/{film}/subtitles/latest").json()

    response = client.get(
        f"/publications/{publication['publication_id']}/subtitles",
        params={"window_start_ms": 2_000, "window_end_ms": 4_000},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [c["line_number"] for c in body["subtitles"]] == [2]
    assert body["subtitles"][0]["start_ms"] == 0


def test_window_unknown_version_is_404(client, simple_film):
    _, film = simple_film
    response = client.get(
        f"/films/{film}/subtitles",
        params={
            "output_version": 99,
            "window_start_ms": 0,
            "window_end_ms": 1_000,
        },
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "no_successful_delivery"


def test_window_requires_positive_version(client, simple_film):
    _, film = simple_film
    response = client.get(
        f"/films/{film}/subtitles",
        params={"output_version": 0, "window_start_ms": 0, "window_end_ms": 1_000},
    )
    assert response.status_code == 422


def test_json_body_window_read(client, simple_film):
    _, film = simple_film
    response = client.post(
        f"/films/{film}/subtitles/window",
        json={
            "version": 1,
            "start_ms": 1_500,
            "end_ms": 2_500,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [(c["line_number"], c["start_ms"], c["end_ms"]) for c in body["subtitles"]] == [
        (1, 0, 500),
        (2, 500, 1_000),
    ]


def test_alias_query_names_are_accepted(client, simple_film):
    _, film = simple_film
    response = client.get(
        f"/films/{film}/subtitles",
        params={"version": 1, "start_ms": 1_500, "end_ms": 2_500},
    )
    assert response.status_code == 200, response.text
    assert [
        (c["line_number"], c["start_ms"], c["end_ms"])
        for c in response.json()["subtitles"]
    ] == [(1, 0, 500), (2, 500, 1_000)]


def test_window_without_required_parameters_is_422(client, simple_film):
    _, film = simple_film
    response = client.get(
        f"/films/{film}/subtitles", params={"window_start_ms": 0, "window_end_ms": 1}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "version_required"


# ---------------------------------------------------------------------------
# preparation of the local index
# ---------------------------------------------------------------------------


def test_failed_preparation_returns_no_partial_window_and_can_retry(
    client, simple_film, monkeypatch
):
    _, film = simple_film
    original = store._prepare_window_index

    def explode(conn, publication_id):
        # Write a few rows, then fail: the transaction must roll them back.
        conn.execute(
            """
            INSERT INTO publication_window_entries
                (publication_id, kind, ordinal, occurrence, occurrence_id,
                 start_ms, end_ms, source_reel_id, source_reel_name,
                 line_number, text)
            VALUES (?, 'cue', 0, 1, 'cue:0:0:1', 0, 10, 0, 'x', 0, 'torn')
            """,
            (publication_id,),
        )
        raise RuntimeError("index build failed")

    monkeypatch.setattr(store, "_prepare_window_index", explode)
    response = client.get(
        f"/films/{film}/subtitles",
        params={
            "output_version": 1,
            "window_start_ms": 0,
            "window_end_ms": 6_000,
        },
    )
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "window_index_unavailable"
    assert "subtitles" not in response.json()

    with db.read_conn(os.environ["SUBTITLE_DB_PATH"]) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM publication_window_entries"
            ).fetchone()["n"]
            == 0
        )
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM publication_caches").fetchone()["n"]
            == 0
        )

    monkeypatch.setattr(store, "_prepare_window_index", original)
    body = window(client, film, 0, 6_000)
    assert [c["line_number"] for c in body["subtitles"]] == [1, 2, 1]


def test_window_read_does_not_traverse_the_whole_publication(client, simple_film):
    """After preparation, a window read must not scan the cue rows again."""

    _, film = simple_film
    window(client, film, 0, 6_000)  # first read prepares the index

    with db.read_conn(os.environ["SUBTITLE_DB_PATH"]) as conn:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        publication = store.publication_for_version(conn, film, 1)
        store.publication_window(conn, publication["id"], 2_000, 2_500)
        conn.set_trace_callback(None)

    sql = " ".join(statements).lower()
    assert "publication_cues" not in sql
    assert "publication_reviews" not in sql
    assert "publication_window_buckets" in sql


def test_index_size_does_not_grow_with_timecode_span(client):
    """Two identical films at different absolutes use the same index size."""

    def build(name, offset):
        reel = make_reel(client, name)
        film = make_film(client, name)
        publish(
            client,
            film,
            [seg(reel, 0, 10_000, offset)],
            [
                (
                    reel,
                    [
                        {"number": n, "start_ms": n * 1_000, "end_ms": n * 1_000 + 500,
                         "text": f"l{n}"}
                        for n in range(10)
                    ],
                )
            ],
        )
        latest = client.get(f"/films/{film}/subtitles/latest").json()
        response = client.get(
            f"/publications/{latest['publication_id']}/subtitles",
            params={"window_start_ms": offset, "window_end_ms": offset + 10_000},
        )
        assert response.status_code == 200, response.text
        return latest["publication_id"]

    near = build("near", 0)
    far = build("far", 10**12)

    with db.read_conn(os.environ["SUBTITLE_DB_PATH"]) as conn:
        def measure(publication_id):
            entries = conn.execute(
                "SELECT COUNT(*) AS n FROM publication_window_entries "
                "WHERE publication_id = ?",
                (publication_id,),
            ).fetchone()["n"]
            buckets = conn.execute(
                "SELECT COUNT(*) AS n FROM publication_window_buckets "
                "WHERE publication_id = ?",
                (publication_id,),
            ).fetchone()["n"]
            return entries, buckets

        assert measure(near) == measure(far)
        entries, buckets = measure(far)
        assert entries == 10
        assert buckets <= 2 * entries  # bounded fanout per entry


def test_unprepared_index_does_not_serve_stale_rows(client, simple_film):
    """A publication marked ready keeps returning its own frozen content."""

    _, film = simple_film
    first = window(client, film, 0, 6_000)

    # Asking for a different window must not rebuild or change the index.
    second = window(client, film, 4_000, 6_000)
    assert [c["occurrence_id"] for c in second["subtitles"]] == [
        first["subtitles"][2]["occurrence_id"]
    ]
