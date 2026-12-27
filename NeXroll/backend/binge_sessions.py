"""Binge sessions: is the episode starting the first one of a show's run?

A viewer who starts a show and lets the next episodes play back to back should
get the prerolls once, before the first episode, not before every episode. The
Jellyfin and Emby plugins send the series and the viewer with each intros
request (``series_id`` and the ``X-Plugin-User-Id`` header); this module
remembers, per media server, viewer and series, which episode was started last
and when. The "First episode of a binge" sequence rule in
``sequence_conditions.py`` uses that to decide whether a block plays.

State is one row per (server, viewer, series) in ``binge_sessions``, updated on
every episode intros request — including ones where no binge rule plays — so
the window keeps sliding while a viewer watches. A request that does not name
a series (an older plugin) records nothing and returns None, which leaves the
rule unknown (its Otherwise plays), the same way genre and media-type rules
behave without the plugin's details.
"""
from __future__ import annotations

import datetime
import threading
from typing import Optional

from sqlalchemy.exc import IntegrityError

from backend import models
from backend.sequence_conditions import BingeState
from backend.timeutil import utcnow

# A show nobody has watched for this long is forgotten. Rows are one per show
# and viewer, so the table stays small; the rule's own window is at most a day.
RETENTION_DAYS = 30

# SQLite writes are serialized in this process; two playbacks starting at once
# (two viewers, two shows) must not both insert the same (server, viewer, show).
_lock = threading.Lock()


def _key(server_type, user_key, series_id) -> tuple[str, str, str]:
    return (
        str(server_type or "").strip().lower(),
        str(user_key or "").strip(),
        str(series_id or "").strip(),
    )


def _state(row, item_id: str) -> BingeState:
    return BingeState(
        current_item_id=item_id,
        previous_item_id=row.last_item_id if row is not None else None,
        previous_played_at=row.last_played_at if row is not None else None,
    )


def note_episode_play(db, server_type, user_key, series_id, item_id,
                      now: Optional[datetime.datetime] = None) -> Optional[BingeState]:
    """Record that an episode is starting; return where it sits in the binge.

    The returned BingeState describes the last episode of this series the same
    viewer started on this server before this request (None when there is no
    record). None is returned instead of a state when the request does not name
    both a series and an episode, so the rule stays unknown.

    Call this once per playback start, before resolving the intros, so the
    rule sees the previous episode rather than this one.
    """
    server, user, series = _key(server_type, user_key, series_id)
    item = str(item_id or "").strip()
    if not series or not item:
        return None
    now = now or utcnow()
    cutoff = now - datetime.timedelta(days=RETENTION_DAYS)

    with _lock:
        # Forget shows nobody has watched in a while, before reading this one:
        # a viewer returning after a month starts a fresh session.
        (
            db.query(models.BingeSession)
            .filter(models.BingeSession.last_played_at < cutoff)
            .delete(synchronize_session=False)
        )

        row = (
            db.query(models.BingeSession)
            .filter(
                models.BingeSession.server_type == server,
                models.BingeSession.user_key == user,
                models.BingeSession.series_id == series,
            )
            .first()
        )
        state = _state(row, item)

        if row is None:
            row = models.BingeSession(server_type=server, user_key=user, series_id=series)
            db.add(row)
        row.last_item_id = item
        row.last_played_at = now
        try:
            db.commit()
        except IntegrityError:
            # Another process inserted the row between our read and write.
            db.rollback()
            row = (
                db.query(models.BingeSession)
                .filter(
                    models.BingeSession.server_type == server,
                    models.BingeSession.user_key == user,
                    models.BingeSession.series_id == series,
                )
                .first()
            )
            if row is None:
                return state
            state = _state(row, item)
            row.last_item_id = item
            row.last_played_at = now
            db.commit()
        return state
