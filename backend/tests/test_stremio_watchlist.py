"""Stremio library ↔ native watchlist reconcile (routers/sync.py)."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.dialects import postgresql as _pg
from sqlalchemy.sql import Select as _SASelect

from core import stremio
from models.connections import MediaServerConnection
from routers import auth, sync


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDB:
    """Serves what _reconcile_stremio_watchlist itself executes: the
    connection load, the baseline re-read and the baseline write."""

    def __init__(self, baseline, conn):
        self._baseline = baseline
        self.conn = conn
        self.baseline_writes = []
        self.commit = AsyncMock()
        self.rollback = AsyncMock()
        self.flush = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def get(self, model, obj_id):
        return self.conn

    async def execute(self, stmt):
        if isinstance(stmt, _SASelect):
            return _Result(self._baseline)
        params = stmt.compile(dialect=_pg.dialect()).params
        self.baseline_writes.append(params.get("stremio_watchlist_synced_keys"))
        return SimpleNamespace()


def _conn(pull=True, push=True):
    return MediaServerConnection(
        id=2, user_id=1, type="stremio", token="auth-key",
        stremio_sync_watchlist=pull, stremio_push_watchlist=push,
    )


def _item(content_id, kind="movie", *, removed=False, temp=False, offset=0):
    return {
        "_id": content_id,
        "type": kind,
        "name": content_id,
        "removed": removed,
        "temp": temp,
        "_mtime": "2026-01-01T00:00:00.000Z",
        "state": {"timeOffset": offset},
    }


class StremioWatchlistItemsTests(unittest.TestCase):
    def test_only_real_library_movies_and_series_count(self):
        items = [
            _item("tt1"),
            _item("tt2", "series"),
            _item("tt3", removed=True),
            _item("tt4", removed=True, temp=True, offset=100),
            _item("tt5", "channel"),
            _item("not-an-id"),
            _item("tmdb:6"),
        ]
        self.assertEqual(
            [item["_id"] for item in sync._stremio_watchlist_items(items)],
            ["tt1", "tt2", "tmdb:6"],
        )

    def test_removal_keeps_resumable_items_in_continue_watching(self):
        removed = sync._stremio_watchlist_remove_change(_item("tt1", offset=500), "now")
        self.assertTrue(removed["removed"])
        self.assertTrue(removed["temp"])
        self.assertEqual(removed["_mtime"], "2026-01-01T00:00:00.001Z")

        finished = sync._stremio_watchlist_remove_change(_item("tt1"), "now")
        self.assertTrue(finished["removed"])
        self.assertFalse(finished["temp"])


class StremioWatchlistReconcileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sync._stremio_watchlist_tmdb_cache.clear()
        sync._stremio_push_locks.clear()

    async def _run(
        self,
        db,
        remote_items,
        local_state,
        applied_local,
        *,
        resolved,
        add_changes=([], set()),
        put=None,
    ):
        apply_local = AsyncMock(return_value=applied_local)
        add = AsyncMock(return_value=add_changes)
        put = put or AsyncMock()
        with patch.object(sync, "async_sessionmaker", return_value=lambda *a, **k: db), \
             patch.object(sync.stremio, "datastore_get", AsyncMock(return_value=remote_items)), \
             patch.object(sync.stremio, "datastore_put", put), \
             patch.object(sync, "_resolve_nuvio_tmdb_ids", AsyncMock(return_value=resolved)), \
             patch.object(sync, "_load_local_watchlist_state", AsyncMock(return_value=local_state)), \
             patch.object(sync, "_apply_local_watchlist_changes", apply_local), \
             patch.object(sync, "_stremio_watchlist_add_changes", add):
            stats = await sync._reconcile_stremio_watchlist(1, db.conn.id, "tmdb-key")
        plan = apply_local.call_args.args[4] if apply_local.call_args else None
        return plan, stats, add, put

    async def test_first_sync_is_purely_additive_both_ways(self):
        db = _FakeDB(None, _conn())
        plan, stats, add, put = await self._run(
            db,
            [_item("tt1"), _item("tt3", removed=True)],
            (SimpleNamespace(id=10), {"show:2": (22, "Show")}),
            applied_local={"movie:1", "show:2"},
            resolved={"tt1": 1},
            add_changes=([{"_id": "tt2"}], set()),
        )
        self.assertEqual(plan.add_local, {"movie:1"})
        self.assertEqual(plan.remove_local, frozenset())
        self.assertEqual(add.call_args.args[2], ["show:2"])
        put.assert_awaited_once_with("auth-key", [{"_id": "tt2"}])
        self.assertEqual(db.baseline_writes, [["movie:1", "show:2"]])
        self.assertEqual(stats["pushed_added"], 1)

    async def test_removed_from_stremio_leaves_the_watchlist(self):
        db = _FakeDB(["movie:1"], _conn())
        plan, _, _, put = await self._run(
            db, [], (SimpleNamespace(id=10), {"movie:1": (11, "Movie")}),
            applied_local=set(), resolved={},
        )
        self.assertEqual(plan.remove_local, {"movie:1"})
        put.assert_not_awaited()
        self.assertEqual(db.baseline_writes, [[]])

    async def test_removed_from_watchlist_leaves_the_stremio_library(self):
        db = _FakeDB(["movie:1"], _conn())
        _, stats, _, put = await self._run(
            db, [_item("tt1", offset=300)], (SimpleNamespace(id=10), {}),
            applied_local=set(), resolved={"tt1": 1},
        )
        pushed = put.await_args.args[1]
        self.assertEqual([item["_id"] for item in pushed], ["tt1"])
        self.assertTrue(pushed[0]["removed"])
        self.assertTrue(pushed[0]["temp"])  # still in Continue Watching
        self.assertNotIn("title", pushed[0])
        self.assertEqual(stats["pushed_removed"], 1)
        self.assertEqual(db.baseline_writes, [[]])

    async def test_unmatched_library_item_is_not_read_as_a_removal(self):
        db = _FakeDB(["movie:1", "movie:9"], _conn())
        local = {"movie:1": (11, "A"), "movie:9": (19, "B")}
        plan, _, _, _ = await self._run(
            db, [_item("tt1"), _item("tt9")], (SimpleNamespace(id=10), local),
            applied_local={"movie:1", "movie:9"}, resolved={"tt1": 1},
        )
        self.assertEqual(plan.remove_local, frozenset())
        self.assertEqual(db.baseline_writes, [["movie:1", "movie:9"]])

    async def test_failed_put_keeps_changes_pending(self):
        db = _FakeDB(["movie:1"], _conn())
        put = AsyncMock(side_effect=stremio.StremioAPIError("down"))
        await self._run(
            db, [_item("tt1")],
            (SimpleNamespace(id=10), {"movie:1": (11, "A"), "movie:5": (15, "B")}),
            applied_local={"movie:1", "movie:5"}, resolved={"tt1": 1},
            add_changes=([{"_id": "tt5"}], set()), put=put,
        )
        # movie:5 stays out of the baseline, so it is pushed again next run.
        self.assertEqual(db.baseline_writes, [["movie:1"]])

    async def test_suppressed_run_changes_nothing(self):
        baseline = [f"movie:{i}" for i in range(12)]
        db = _FakeDB(baseline, _conn())
        local = {key: (i, "T") for i, key in enumerate(baseline)}
        plan, _, _, put = await self._run(
            db, [], (SimpleNamespace(id=10), local), applied_local=set(), resolved={},
        )
        self.assertIsNone(plan)
        put.assert_not_awaited()
        self.assertEqual(db.baseline_writes, [])

    async def test_disabled_flags_do_nothing(self):
        db = _FakeDB(["movie:1"], _conn(pull=False, push=False))
        fetch = AsyncMock()
        with patch.object(sync, "async_sessionmaker", return_value=lambda *a, **k: db), \
             patch.object(sync.stremio, "datastore_get", fetch):
            await sync._reconcile_stremio_watchlist(1, db.conn.id, "tmdb-key")
        fetch.assert_not_called()

    async def test_fetch_failure_is_swallowed_and_rolled_back(self):
        db = _FakeDB(["movie:1"], _conn())
        with patch.object(sync, "async_sessionmaker", return_value=lambda *a, **k: db), \
             patch.object(sync.stremio, "datastore_get", AsyncMock(side_effect=RuntimeError("down"))):
            await sync._reconcile_stremio_watchlist(1, db.conn.id, "tmdb-key")
        db.rollback.assert_awaited()
        self.assertEqual(db.baseline_writes, [])


class StremioCollectionPushInWatchlistModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_collection_library_is_not_pushed_or_removed(self):
        connection = SimpleNamespace(
            id=44, token="auth-key", type="stremio",
            push_collection=True, push_watched=False, push_playback=False,
            stremio_pushed_library_ids=["tt1"], stremio_watchlist_mode=True,
        )
        build = AsyncMock(return_value=[{"content_id": "tt2", "content_type": "movie"}])
        put = AsyncMock()
        with patch("routers.sync._build_nuvio_library_items", build), \
             patch.object(stremio, "datastore_get", AsyncMock(return_value=[_item("tt1")])), \
             patch.object(stremio, "datastore_put", put):
            changed = await sync._push_stremio_connection(SimpleNamespace(), connection, 7, api_key="k")
        build.assert_not_called()
        self.assertEqual(changed, 0)
        put.assert_not_awaited()
        self.assertEqual(connection.stremio_pushed_library_ids, ["tt1"])


class StremioLibraryModeTests(unittest.TestCase):
    def _conn(self, **flags):
        defaults = dict(
            sync_collection=True, push_collection=True,
            stremio_sync_watchlist=False, stremio_push_watchlist=False,
        )
        return SimpleNamespace(**{**defaults, **flags})

    def test_turning_on_the_watchlist_turns_off_the_collection(self):
        update = {"stremio_sync_watchlist": True, "sync_collection": True, "push_collection": True}
        auth._resolve_stremio_library_mode(self._conn(), update, dict(update))
        self.assertFalse(update["sync_collection"])
        self.assertFalse(update["push_collection"])
        self.assertIsNone(update["stremio_pushed_library_ids"])

    def test_turning_on_the_collection_turns_off_the_watchlist(self):
        update = {"push_collection": True}
        auth._resolve_stremio_library_mode(
            self._conn(push_collection=False, stremio_sync_watchlist=True), update, dict(update),
        )
        self.assertFalse(update["stremio_sync_watchlist"])
        self.assertFalse(update["stremio_push_watchlist"])
        self.assertTrue(update["push_collection"])

    def test_unrelated_update_keeps_watchlist_mode_exclusive(self):
        update = {"sync_watched": True}
        auth._resolve_stremio_library_mode(
            self._conn(stremio_push_watchlist=True), update, dict(update),
        )
        self.assertFalse(update["sync_collection"])
        self.assertFalse(update["push_collection"])


class StremioWatchlistPushEnabledTests(unittest.TestCase):
    def test_watchlist_only_connection_is_push_enabled(self):
        conn = MediaServerConnection(
            type="stremio", push_collection=False, push_watched=False, push_playback=False,
            push_ratings=False, plex_push_watchlist=False, stremio_push_watchlist=True,
        )
        self.assertTrue(conn.push_enabled)
        self.assertTrue(conn.stremio_watchlist_mode)
