"""The "First episode of a binge" sequence rule and the binge_sessions state.

A viewer who starts a show and lets the next episodes play back to back should
get the prerolls once, before the first episode, not before every episode. The
Jellyfin and Emby plugins send the show and the viewer with each intros
request; the backend remembers the last episode started per server, viewer and
show in ``binge_sessions`` (backend/binge_sessions.py), and the ``binge_first``
rule compares that with its window (backend/sequence_conditions.py).

These tests cover the rule on its own, the state transitions of
``note_episode_play``, the ``/plugin/intros`` wiring and the
``/sequences/evaluate-conditions`` preview.
"""

import ast
import copy
import datetime
import json
from typing import Optional

import pytest
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend import binge_sessions, keyless_plugins, models, scheduler as sched
from backend.sequence_conditions import (
    BingeState,
    PlaybackContext,
    block_to_play,
    chain_choice,
    condition_holds,
    describe_condition,
    evaluate_rule,
    in_chain,
    needs_evaluation,
    sequence_block_to_play,
)
from backend.timeutil import utcnow
from tests.test_trailer_filters import main_ast, route

NOW = datetime.datetime(2026, 12, 26, 20, 0)
MINUTE = datetime.timedelta(minutes=1)
HOUR = datetime.timedelta(hours=1)


def rule(**extra):
    return {"kind": "binge_first", **extra}


def cond(*rules, match="all"):
    return {"match": match, "rules": list(rules)}


def ctx(media_type="Episode", binge=None, now_utc=NOW):
    return PlaybackContext(now=NOW, media_type=media_type, binge=binge, now_utc=now_utc)


def state(current="ep-2", previous="ep-1", minutes_ago=10):
    previous_at = None if previous is None else NOW - datetime.timedelta(minutes=minutes_ago)
    return BingeState(current_item_id=current, previous_item_id=previous, previous_played_at=previous_at)


# ---------------------------------------------------------------------------
# The rule on its own
# ---------------------------------------------------------------------------

def test_a_movie_is_unknown():
    assert evaluate_rule(rule(), ctx(media_type="Movie", binge=state())) is None


def test_missing_binge_state_is_unknown():
    assert evaluate_rule(rule(), ctx(media_type="Episode", binge=None)) is None


@pytest.mark.parametrize("media_type,binge", [
    ("Movie", state()),
    ("Episode", None),
    (None, state()),
])
def test_unknown_is_never_met_even_when_negated(media_type, binge):
    negated = rule(negate=True)
    assert evaluate_rule(negated, ctx(media_type=media_type, binge=binge)) is None
    assert condition_holds(cond(negated), ctx(media_type=media_type, binge=binge)) is False


def test_the_first_episode_of_a_show_is_first():
    assert evaluate_rule(rule(), ctx(binge=state(previous=None))) is True


def test_the_same_episode_starting_again_is_still_its_own_showing():
    # A resume, restart or retried request names the same episode as last time.
    binge = state(current="ep-1", previous="ep-1", minutes_ago=5)
    assert evaluate_rule(rule(), ctx(binge=binge)) is True
    # Even when that gap is already past the window: it is the same episode.
    assert evaluate_rule(rule(window_minutes=1), ctx(binge=binge)) is True


def test_a_different_episode_of_the_same_show_within_the_window_continues_the_binge():
    assert evaluate_rule(rule(), ctx(binge=state(current="ep-2", previous="ep-1", minutes_ago=30))) is False


def test_a_gap_of_at_least_the_window_starts_a_new_binge():
    # Default window is 120 minutes.
    assert evaluate_rule(rule(), ctx(binge=state(minutes_ago=119))) is False
    assert evaluate_rule(rule(), ctx(binge=state(minutes_ago=120))) is True
    assert evaluate_rule(rule(), ctx(binge=state(minutes_ago=121))) is True


def test_custom_window_minutes():
    thirty = rule(window_minutes=30)
    assert evaluate_rule(thirty, ctx(binge=state(minutes_ago=29))) is False
    assert evaluate_rule(thirty, ctx(binge=state(minutes_ago=30))) is True
    sixty = rule(window_minutes=60)
    assert evaluate_rule(sixty, ctx(binge=state(minutes_ago=59))) is False
    assert evaluate_rule(sixty, ctx(binge=state(minutes_ago=60))) is True


@pytest.mark.parametrize("raw,effective_minutes", [
    (0, 1),
    (-30, 1),
    (1, 1),
    (1440, 1440),
    (99999, 1440),
    ("garbage", 120),
    (None, 120),
])
def test_window_minutes_is_clamped_to_one_minute_through_a_day(raw, effective_minutes):
    r = rule(window_minutes=raw)
    inside = datetime.timedelta(minutes=effective_minutes) - datetime.timedelta(seconds=1)
    at_edge = datetime.timedelta(minutes=effective_minutes)
    assert evaluate_rule(r, ctx(binge=state(minutes_ago=inside.total_seconds() / 60))) is False
    assert evaluate_rule(r, ctx(binge=state(minutes_ago=at_edge.total_seconds() / 60))) is True


def test_the_rule_reads_well():
    assert describe_condition(cond(rule())) == (
        "the first episode of a binge (no episode of the show in the last 2 hours)")
    assert describe_condition(cond(rule(window_minutes=30))) == (
        "the first episode of a binge (no episode of the show in the last 30 minutes)")
    assert describe_condition(cond(rule(window_minutes=60))) == (
        "the first episode of a binge (no episode of the show in the last 1 hour)")
    assert describe_condition(cond(rule(window_minutes=1440))) == (
        "the first episode of a binge (no episode of the show in the last 24 hours)")
    assert describe_condition(cond(rule(window_minutes=99999))) == (
        "the first episode of a binge (no episode of the show in the last 24 hours)")
    assert describe_condition(cond(rule(window_minutes=0))) == (
        "the first episode of a binge (no episode of the show in the last 1 minute)")
    assert describe_condition(cond(rule(window_minutes=1))) == (
        "the first episode of a binge (no episode of the show in the last 1 minute)")
    assert describe_condition(cond(rule(negate=True))) == (
        "not the first episode of a binge (no episode of the show in the last 2 hours)")


def test_block_to_play_skips_or_takes_otherwise_when_the_binge_continues():
    otherwise = {"type": "fixed", "preroll_ids": [2]}
    guarded = {"type": "fixed", "preroll_ids": [1], "condition": cond(rule())}
    skipped = dict(guarded)

    assert block_to_play(guarded, ctx(binge=state(previous=None))) is guarded
    assert block_to_play(skipped, ctx(binge=state(minutes_ago=30))) is None

    with_otherwise = dict(guarded, otherwise=otherwise)
    assert block_to_play(with_otherwise, ctx(binge=state(previous=None))) is with_otherwise
    assert block_to_play(with_otherwise, ctx(binge=state(minutes_ago=30))) is otherwise
    # Unknown (a movie, or no show named) also falls to the Otherwise.
    assert block_to_play(with_otherwise, ctx(media_type="Movie", binge=state())) is otherwise
    assert block_to_play(with_otherwise, ctx(binge=None)) is otherwise


# ---------------------------------------------------------------------------
# binge_sessions.note_episode_play
# ---------------------------------------------------------------------------

@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    session = sessionmaker(bind=engine)()
    session.add(models.Setting(timezone="UTC"))
    session.commit()
    yield session
    session.close()


def rows(engine):
    with sessionmaker(bind=engine)() as session:
        return session.query(models.BingeSession).order_by(models.BingeSession.id).all()


T0 = datetime.datetime(2026, 12, 26, 20, 0)


def test_first_play_records_the_row_and_returns_no_previous(db, engine):
    result = binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-1", "ep-1", now=T0)
    assert result == BingeState(current_item_id="ep-1", previous_item_id=None, previous_played_at=None)
    stored = rows(engine)
    assert len(stored) == 1
    row = stored[0]
    assert (row.server_type, row.user_key, row.series_id) == ("jellyfin", "user-1", "show-1")
    assert row.last_item_id == "ep-1" and row.last_played_at == T0


def test_second_episode_returns_the_previous_item_and_timestamp(db):
    first = binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-1", "ep-1", now=T0)
    assert first.previous_item_id is None

    second = binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-1", "ep-2", now=T0 + 10 * MINUTE)
    assert second.current_item_id == "ep-2"
    assert second.previous_item_id == "ep-1"
    assert second.previous_played_at == T0

    row = db.query(models.BingeSession).one()
    assert row.last_item_id == "ep-2" and row.last_played_at == T0 + 10 * MINUTE


def test_same_episode_again_returns_itself_as_the_previous(db):
    binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-1", "ep-1", now=T0)
    again = binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-1", "ep-1", now=T0 + 5 * MINUTE)
    assert again.current_item_id == "ep-1"
    assert again.previous_item_id == "ep-1"
    assert again.previous_played_at == T0
    assert len(rows(db.get_bind())) == 1


def test_state_is_independent_per_series_viewer_and_server(db, engine):
    assert binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-a", "ep-1", now=T0).previous_item_id is None
    # Another show, another viewer, another server: each is a fresh binge.
    for server, user, show in [("Jellyfin", "user-1", "show-b"),
                               ("Jellyfin", "user-2", "show-a"),
                               ("Emby", "user-1", "show-a")]:
        result = binge_sessions.note_episode_play(db, server, user, show, "ep-1", now=T0 + MINUTE)
        assert result.previous_item_id is None, (server, user, show)
    assert len(rows(engine)) == 4

    # The original show still remembers its episode.
    same = binge_sessions.note_episode_play(db, "jellyfin", "user-1", "show-a", "ep-2", now=T0 + 2 * MINUTE)
    assert same.previous_item_id == "ep-1" and same.previous_played_at == T0


def test_server_type_is_normalized_before_matching(db, engine):
    binge_sessions.note_episode_play(db, " Jellyfin ", "user-1", " show-1 ", "ep-1", now=T0)
    result = binge_sessions.note_episode_play(db, "JELLYFIN", "user-1", "show-1", "ep-2", now=T0 + MINUTE)
    assert result.previous_item_id == "ep-1"
    assert len(rows(engine)) == 1


@pytest.mark.parametrize("series_id,item_id", [
    (None, "ep-1"),
    ("", "ep-1"),
    ("   ", "ep-1"),
    ("show-1", None),
    ("show-1", ""),
    ("show-1", "  "),
    (None, None),
])
def test_blank_series_or_item_returns_none_and_writes_nothing(db, engine, series_id, item_id):
    assert binge_sessions.note_episode_play(db, "Jellyfin", "user-1", series_id, item_id, now=T0) is None
    assert rows(engine) == []


def test_a_show_unwatched_for_over_30_days_is_forgotten(db, engine):
    binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-a", "ep-1", now=T0)
    binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-b", "ep-1", now=T0)
    # Played again 10 days later: recent enough to survive the next prune.
    binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-c", "ep-1", now=T0 + datetime.timedelta(days=10))

    later = T0 + datetime.timedelta(days=31)
    result = binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-a", "ep-2", now=later)
    # show-a's old row was pruned, so this is a fresh binge.
    assert result.previous_item_id is None and result.previous_played_at is None
    assert result.current_item_id == "ep-2"
    remaining = {row.series_id for row in rows(engine)}
    assert remaining == {"show-a", "show-c"}


def test_a_row_exactly_30_days_old_is_kept(db):
    binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-a", "ep-1", now=T0)
    at_boundary = T0 + datetime.timedelta(days=30)
    result = binge_sessions.note_episode_play(db, "Jellyfin", "user-1", "show-a", "ep-2", now=at_boundary)
    assert result.previous_item_id == "ep-1" and result.previous_played_at == T0


def test_playback_context_passes_the_binge_state_through(db):
    binge = BingeState(current_item_id="ep-2", previous_item_id="ep-1",
                       previous_played_at=utcnow() - 10 * MINUTE)
    context = sched.playback_context(db, media_type="Episode", binge=binge)
    assert context.binge is binge
    assert context.media_type == "episode"
    assert evaluate_rule(rule(), context) is False
    assert evaluate_rule(rule(), sched.playback_context(db, media_type="Episode")) is None


# ---------------------------------------------------------------------------
# /plugin/intros integration
# ---------------------------------------------------------------------------

def load_plugin_get_intros(engine):
    """The real /plugin/intros handler, lifted from main.py onto a bare app.

    main.py itself is not imported (it starts a lot of machinery at import
    time); the handler and ``_resolve_current_intros`` are compiled from the
    module's AST, with the real FastAPI decorators so TestClient exercises
    query parameters, headers and the response body.
    """
    app = FastAPI()
    SessionLocal = sessionmaker(bind=engine)

    def get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    env = dict(
        app=app, Request=Request, Depends=Depends, Query=Query, Optional=Optional,
        HTTPException=HTTPException, Session=Session, get_db=get_db,
        models=models, keyless_plugins=keyless_plugins, utcnow=utcnow,
        validate_api_key=lambda value, perm, db: None,
        PLUGIN_CLIENTS={},
        self_update=type("SelfUpdate", (), {"note_playback": staticmethod(lambda: None)})(),
        binge_sessions=binge_sessions,
        _resolve_current_intros=route("_resolve_current_intros"),
        _plugin_play_list=lambda setting, paths, mode, rotation=None: list(paths),
        _build_stream_url=lambda base_url, path: f"{base_url}/plugin/stream?p={path}",
        _file_version=lambda path: "1-1",
        log_event=lambda *args, **kwargs: None,
        os=__import__("os"),
    )
    tree = main_ast()
    node = copy.deepcopy(next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "plugin_get_intros"))
    node.returns = None
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                 "<main-plugin-intros>", "exec"), env)
    return TestClient(app)


@pytest.fixture
def binge_plugin(db, engine, tmp_path):
    """A schedule whose only block plays one preroll on a show's first episode.

    The block has no Otherwise, so a later episode of the same binge skips it.
    The active category holds a different preroll, to prove a skipped block
    does not fall back to it.
    """
    paths = {}
    for name in ("first", "fallback"):
        path = tmp_path / f"{name}.mp4"
        path.write_bytes(b"video")
        category = models.Category(name=name)
        db.add(category)
        db.flush()
        preroll = models.Preroll(filename=path.name, path=str(path), category_id=category.id, enabled=True)
        db.add(preroll)
        db.flush()
        paths[name] = (category, preroll, str(path))
    blocks = [{"type": "fixed", "preroll_ids": [paths["first"][1].id],
               "condition": {"match": "all", "rules": [{"kind": "binge_first"}]}}]
    schedule = models.Schedule(name="Binge", type="daily", start_date=datetime.datetime(2026, 1, 1),
                               sequence=json.dumps(blocks), is_active=True)
    db.add(schedule)
    db.flush()
    setting = db.query(models.Setting).first()
    setting.active_schedule_id = schedule.id
    setting.active_category = paths["fallback"][0].id
    db.commit()
    yield load_plugin_get_intros(engine), paths["first"][2]
    keyless_plugins.reset()


def get_intros(client, headers=None, **params):
    request_headers = {"X-Plugin-Server-Type": "Jellyfin", **(headers or {})}
    response = client.get("/plugin/intros", params=params, headers=request_headers)
    assert response.status_code == 200, response.text
    return response.json()


def played_paths(client, headers=None, **params):
    return [item["Path"] for item in get_intros(client, headers=headers, **params)["Items"]]


EPISODE = {"media_type": "Episode"}
USER = {"X-Plugin-User-Id": "user-1"}


def test_the_first_episode_of_a_show_plays_the_preroll(binge_plugin):
    client, first_path = binge_plugin
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]


def test_a_later_episode_of_the_same_show_in_the_window_plays_nothing(binge_plugin, engine):
    client, first_path = binge_plugin
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]

    later = get_intros(client, headers=USER, item_id="ep-2", series_id="show-1", **EPISODE)
    assert later["Items"] == [] and later["TotalRecordCount"] == 0
    # The skipped episode still moved the binge forward.
    with sessionmaker(bind=engine)() as session:
        row = session.query(models.BingeSession).one()
        assert row.last_item_id == "ep-2"


def test_a_different_show_starts_its_own_binge(binge_plugin):
    client, first_path = binge_plugin
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]
    # Same episode id, different show: never watched before.
    assert played_paths(client, headers=USER, item_id="ep-2", series_id="show-2", **EPISODE) == [first_path]


def test_a_different_viewer_starts_its_own_binge(binge_plugin):
    client, first_path = binge_plugin
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]
    other = {"X-Plugin-User-Id": "user-2"}
    assert played_paths(client, headers=other, item_id="ep-2", series_id="show-1", **EPISODE) == [first_path]


def test_a_different_server_starts_its_own_binge(binge_plugin):
    client, first_path = binge_plugin
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]
    emby = {**USER, "X-Plugin-Server-Type": "Emby"}
    assert played_paths(client, headers=emby, item_id="ep-2", series_id="show-1", **EPISODE) == [first_path]


def test_the_same_episode_restarted_still_plays(binge_plugin):
    client, first_path = binge_plugin
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]
    # Moving on to the next episode is the binge continuing.
    assert played_paths(client, headers=USER, item_id="ep-2", series_id="show-1", **EPISODE) == []
    # The same episode starting again (a resume or restart) is its own showing.
    assert played_paths(client, headers=USER, item_id="ep-2", series_id="show-1", **EPISODE) == [first_path]


def test_the_user_id_query_parameter_works_like_the_header(binge_plugin):
    client, first_path = binge_plugin
    assert played_paths(client, item_id="ep-1", series_id="show-1", user_id="user-1", **EPISODE) == [first_path]
    assert played_paths(client, item_id="ep-2", series_id="show-1", user_id="user-1", **EPISODE) == []
    # A different viewer via the query parameter is a new binge.
    assert played_paths(client, item_id="ep-2", series_id="show-1", user_id="user-2", **EPISODE) == [first_path]


def test_a_movie_never_records_or_plays_on_the_binge_rule(binge_plugin, engine):
    client, _ = binge_plugin
    # A movie with a series id is still a movie: the rule is unknown, so skipped.
    assert played_paths(client, headers=USER, media_type="Movie", item_id="movie-1", series_id="show-1") == []
    assert rows(engine) == []


def test_an_episode_without_a_show_is_unknown_and_records_nothing(binge_plugin, engine):
    client, _ = binge_plugin
    # An older plugin sends no series_id: the rule is unknown (skipped), not a guess.
    assert played_paths(client, headers=USER, item_id="ep-1", **EPISODE) == []
    assert rows(engine) == []


def test_a_whole_pool_request_does_not_touch_the_binge(binge_plugin, engine):
    client, first_path = binge_plugin
    pool = played_paths(client, headers=USER, item_id="0", series_id="show-1", all="1", **EPISODE)
    assert pool == [first_path]
    assert rows(engine) == []
    # The next real playback is still the show's first episode.
    assert played_paths(client, headers=USER, item_id="ep-1", series_id="show-1", **EPISODE) == [first_path]


# ---------------------------------------------------------------------------
# /sequences/evaluate-conditions preview
# ---------------------------------------------------------------------------

def preview_evaluator():
    return route(
        "evaluate_sequence_conditions",
        BingeState=BingeState,
        HTTPException=HTTPException,
        needs_evaluation=needs_evaluation,
        sequence_block_to_play=sequence_block_to_play,
        describe_condition=describe_condition,
        in_chain=in_chain,
        chain_choice=chain_choice,
    )


BINGE_BLOCK = {
    "type": "fixed",
    "preroll_ids": [1],
    "condition": {"match": "all", "rules": [{"kind": "binge_first"}]},
}


def evaluate(evaluate_fn, db, binge, media_type="episode"):
    # Signature: blocks, media_type, genres, db, audio_format, server, tags, file_path, binge.
    return evaluate_fn([BINGE_BLOCK], media_type, None, db, None, None, None, None, binge)


def test_preview_binge_first_plays_the_block(db):
    result = evaluate(preview_evaluator(), db, "first")
    assert result["blocks"][0]["outcome"] == "plays"
    assert "first episode of a binge" in result["blocks"][0]["reason"]


def test_preview_binge_later_skips_the_block(db):
    result = evaluate(preview_evaluator(), db, "later")
    assert result["blocks"][0]["outcome"] == "skipped"
    assert result["blocks"][0]["block"] is None


def test_preview_position_is_case_and_space_insensitive(db):
    assert evaluate(preview_evaluator(), db, " First ")[ "blocks"][0]["outcome"] == "plays"
    assert evaluate(preview_evaluator(), db, "LATER")["blocks"][0]["outcome"] == "skipped"


def test_preview_without_a_binge_position_is_unknown(db):
    # Omitted (None) or a movie: the rule cannot say, so it is not met.
    assert evaluate(preview_evaluator(), db, None)["blocks"][0]["outcome"] == "skipped"
    assert evaluate(preview_evaluator(), db, "first", media_type="movie")["blocks"][0]["outcome"] == "skipped"


@pytest.mark.parametrize("value", ["sometimes", "", "first,later", "0"])
def test_preview_rejects_an_unknown_binge_position_with_422(db, value):
    with pytest.raises(HTTPException) as raised:
        evaluate(preview_evaluator(), db, value)
    assert raised.value.status_code == 422
