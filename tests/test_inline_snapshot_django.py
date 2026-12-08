from __future__ import annotations

import inspect
import threading
from textwrap import dedent
from typing import Any
from unittest import expectedFailure, mock

import django
import pytest
from django.core.cache import InvalidCacheBackendError, cache, caches
from django.core.cache.backends.base import BaseCache
from django.core.cache.backends.locmem import LocMemCache
from django.core.management import call_command
from django.db import connection, connections
from django.db.backends.utils import logger as sql_logger
from django.db.utils import OperationalError
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils.connection import ConnectionDoesNotExist
from inline_snapshot import snapshot
from unittest_parametrize import ParametrizedTestCase, param, parametrize

from inline_snapshot_django import (
    snapshot_cache_ops,
    snapshot_queries,
    vendor_to_dialect,
)
from tests.models import Character


class SnapshotQueriesTests(ParametrizedTestCase, TestCase):
    databases = {"default", "other"}

    @pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6.0+")
    def test_capture_queries_context_source(self):
        """
        snapshot_queries() copied a lot of code from the upstream
        CaptureQueriesContext, so check for any upstream changes that may be
        worth copying over.
        """
        source = dedent(inspect.getsource(CaptureQueriesContext))
        expected = dedent(
            '''\
            class CaptureQueriesContext:
                """
                Context manager that captures queries executed by the specified connection.
                """

                def __init__(self, connection):
                    self.connection = connection

                def __iter__(self):
                    return iter(self.captured_queries)

                def __getitem__(self, index):
                    return self.captured_queries[index]

                def __len__(self):
                    return len(self.captured_queries)

                @property
                def captured_queries(self):
                    return self.connection.queries[self.initial_queries : self.final_queries]

                def __enter__(self):
                    self.force_debug_cursor = self.connection.force_debug_cursor
                    self.connection.force_debug_cursor = True
                    # Run any initialization queries if needed so that they won't be
                    # included as part of the count.
                    self.connection.ensure_connection()
                    self.initial_queries = len(self.connection.queries_log)
                    self.final_queries = None
                    self.reset_queries_disconnected = request_started.disconnect(reset_queries)
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self.connection.force_debug_cursor = self.force_debug_cursor
                    if self.reset_queries_disconnected:
                        request_started.connect(reset_queries)
                    if exc_type is not None:
                        return
                    self.final_queries = len(self.connection.queries_log)
            '''
        )
        assert source == expected

    @parametrize(
        "kwargs",
        [
            param({}, id="no_extra"),
            param({"extra": 12}, id="extra_not_dict"),
            param({"extra": {}}, id="extra_empty"),
            param({"extra": {"alias": "default"}}, id="extra_alias_only"),
            param({"extra": {"sql": "SELECT 1"}}, id="extra_sql_only"),
            param(
                {"extra": {"alias": "unknown", "sql": "SELECT 1"}},
                id="extra_unknown_alias",
            ),
        ],
    )
    def test_ignored_logging_messages(self, kwargs: dict[str, Any]) -> None:
        """
        Unknown usage of the sql logger should not result in captured queries.
        """
        with snapshot_queries() as snap:
            sql_logger.debug("what", **kwargs)

        assert snap == []

    def test_single_query(self):
        with snapshot_queries() as snap:
            Character.objects.count()
        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
            ]
        )

    def test_multiple_queries(self):
        with snapshot_queries() as snap:
            Character.objects.count()
            Character.objects.count()
        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
                "SELECT ... FROM tests_character",
            ]
        )

    def test_multiple_databases(self):
        with snapshot_queries() as snap:
            Character.objects.using("default").count()
            Character.objects.using("other").count()
            Character.objects.using("default").count()
            Character.objects.using("other").count()

        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
                ("other", "SELECT ... FROM tests_character"),
                "SELECT ... FROM tests_character",
                ("other", "SELECT ... FROM tests_character"),
            ]
        )

    def test_using_default_database(self):
        with snapshot_queries(using="default") as snap:
            Character.objects.count()
            Character.objects.using("other").count()
        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
            ]
        )

    def test_using_other_database(self):
        with snapshot_queries(using="other") as snap:
            Character.objects.using("other").count()
        assert snap == snapshot(
            [
                ("other", "SELECT ... FROM tests_character"),
            ]
        )

    def test_using_other_database_unused(self):
        with snapshot_queries(using="other") as snap:
            Character.objects.count()
        assert snap == snapshot([])

    def test_using_multiple_databases(self):
        with snapshot_queries(using={"default", "other"}) as snap:
            Character.objects.count()
            Character.objects.using("other").count()
        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
                ("other", "SELECT ... FROM tests_character"),
            ]
        )

    def test_using_duplicate_database(self):
        with snapshot_queries(using=["default", "default"]) as snap:
            Character.objects.count()
        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
            ]
        )
        assert connection.force_debug_cursor is False

    def test_using_invalid_database(self):
        with (
            pytest.raises(ConnectionDoesNotExist),
            snapshot_queries(using=["default", "nonexistent"]),
        ):
            pass  # pragma: no cover

        assert connection.force_debug_cursor is False

    def test_nested(self):
        with snapshot_queries() as snap:
            Character.objects.count()
            with snapshot_queries() as snap2:
                Character.objects.count()
        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
                "SELECT ... FROM tests_character",
            ]
        )
        assert snap2 == snapshot(
            [
                "SELECT ... FROM tests_character",
            ]
        )

    @expectedFailure
    def test_threads(self):
        def thread_func():
            Character.objects.count()

        with snapshot_queries() as snap:
            thread = threading.Thread(target=thread_func)
            thread.start()
            thread.join()

        assert snap == [
            "SELECT ... FROM tests_character",
        ]

    def test_vendor_dialect(self):
        with (
            mock.patch.dict(vendor_to_dialect, {"sqlite": "postgresql"}),
            snapshot_queries() as snap,
            connection.cursor() as cursor,
        ):
            try:
                cursor.execute("SELECT JSON_OBJECT(('id'::text) VALUE 1)")
            except OperationalError:
                pass
        assert snap == snapshot(
            [
                "SELECT ...",
            ]
        )

    def test_without_fingerprint(self):
        with snapshot_queries(fingerprint=False) as snap:
            Character.objects.count()
        assert snap == snapshot(
            [
                'SELECT COUNT(*) AS "__count" FROM "tests_character"',
            ]
        )


class SnapshotQueriesDefaultDatabaseOnlyTests(TestCase):
    def test_disallowed_database_not_connected(self):
        # Simulate the 'other' database not being connected yet, as can happen
        # with server-based databases. TestCase forbids connecting to it.
        other = connections["other"]
        with (
            mock.patch.object(other, "connection", None),
            snapshot_queries() as snap,
        ):
            Character.objects.count()

        assert snap == snapshot(
            [
                "SELECT ... FROM tests_character",
            ]
        )
        assert other.force_debug_cursor is False


ORIGINAL_LOCMEM_METHODS = dict(vars(LocMemCache))
ORIGINAL_BASE_METHODS = dict(vars(BaseCache))


class SnapshotCacheOpsTests(ParametrizedTestCase, SimpleTestCase):
    def setUp(self):
        for alias in ("default", "other"):
            caches[alias].clear()

    def test_nothing(self):
        with snapshot_cache_ops() as snap:
            pass
        assert snap == snapshot([])

    def test_cache(self):
        with snapshot_cache_ops() as snap:
            cache.set("key", "val")

        assert snap == snapshot([("set", "key")])

    def test_all_methods(self):
        with snapshot_cache_ops() as snap:
            cache.add("a", 1)
            cache.get("a")
            cache.set("b", 1)
            cache.incr("b")
            cache.decr("b")
            cache.get_or_set("c", 1)
            cache.has_key("c")
            "c" in cache  # noqa: B015
            cache.touch("c")
            cache.incr_version("c")
            cache.decr_version("c", version=2)
            cache.set_many({"e": 1, "d": 2})
            cache.get_many(["e", "d"])
            cache.delete_many(["e", "d"])
            cache.delete("a")
            cache.clear()

        assert snap == snapshot(
            [
                ("add", "a"),
                ("get", "a"),
                ("set", "b"),
                ("incr", "b"),
                ("decr", "b"),
                ("get_or_set", "c"),
                ("has_key", "c"),
                ("has_key", "c"),
                ("touch", "c"),
                ("incr_version", "c"),
                ("decr_version", "c"),
                ("set_many", ["d", "e"]),
                ("get_many", ["d", "e"]),
                ("delete_many", ["d", "e"]),
                ("delete", "a"),
                ("clear", []),
            ]
        )

    def test_keyword_arguments(self):
        with snapshot_cache_ops() as snap:
            cache.get(key="a")
            cache.set_many(data={"b": 1})
            cache.get_many(keys=["b"])
            cache.delete_many(keys=["b"])

        assert snap == snapshot(
            [
                ("get", "a"),
                ("set_many", ["b"]),
                ("get_many", ["b"]),
                ("delete_many", ["b"]),
            ]
        )

    def test_missing_key_argument(self):
        with snapshot_cache_ops() as snap, pytest.raises(TypeError):
            cache.get()  # type: ignore[call-arg]

        assert snap == snapshot([])

    def test_get_many_iterator(self):
        cache.set("a", 1)
        with snapshot_cache_ops() as snap:
            result = cache.get_many(k for k in ["a", "b"])
            result2 = cache.get_many(keys=(k for k in ["a"]))

        assert result == {"a": 1}
        assert result2 == {"a": 1}
        assert snap == snapshot([("get_many", ["a", "b"]), ("get_many", ["a"])])

    def test_non_string_keys(self):
        with snapshot_cache_ops() as snap:
            cache.set(1, "x")
            cache.get_many([2, 1])

        assert snap == snapshot([("set", "#"), ("get_many", ["#", "#"])])

    def test_internal_calls_not_captured(self):
        with snapshot_cache_ops() as snap:
            # BaseCache.get_many() calls get(), incr() calls get() and set()
            cache.get_many(["a", "b"])
            cache.set("c", 1)
            cache.incr("c")

        assert snap == snapshot([("get_many", ["a", "b"]), ("set", "c"), ("incr", "c")])

    def test_get_or_set_callable_default(self):
        def default() -> int:
            caches["other"].get("inner")
            cache.get("inner2")
            return 1

        with snapshot_cache_ops() as snap:
            cache.get_or_set("a", default)
            cache.get_or_set("b", default=default)

        assert snap == snapshot(
            [
                ("get_or_set", "a"),
                ("other", "get", "inner"),
                ("get", "inner#"),
                ("get_or_set", "b"),
                ("other", "get", "inner"),
                ("get", "inner#"),
            ]
        )

    @parametrize(
        "using",
        [
            param("other", id="str"),
            param({"other"}, id="set"),
            param(["other"], id="list"),
        ],
    )
    def test_using_other_cache(self, using: str | set[str] | list[str]) -> None:
        with snapshot_cache_ops(using=using) as snap:
            caches["default"].get("foo")
            caches["other"].get("foo")

        assert snap == [("other", "get", "foo")]

    def test_using_multiple_caches(self):
        with snapshot_cache_ops() as snap:
            caches["default"].get("foo")
            caches["default"].get(key="foo")
            caches["default"].get_many(keys=["foo"])
            caches["other"].set("bar", "baz")
            caches["default"].delete_many(["foo"])

        assert snap == snapshot(
            [
                ("get", "foo"),
                ("get", "foo"),
                ("get_many", ["foo"]),
                ("other", "set", "bar"),
                ("delete_many", ["foo"]),
            ]
        )

    def test_using_invalid_alias(self):
        with (
            pytest.raises(InvalidCacheBackendError),
            snapshot_cache_ops(using=["default", "nonexistent"]),
        ):
            pass  # pragma: no cover

        self.assert_unpatched()

    def test_using_duplicate_alias(self):
        with snapshot_cache_ops(using=["default", "default"]) as snap:
            cache.get("a")

        assert snap == snapshot([("get", "a")])
        self.assert_unpatched()

    def test_nested(self):
        with snapshot_cache_ops() as outer:
            cache.get("a")
            with snapshot_cache_ops() as inner:
                cache.get("b")
            cache.get("c")

        assert outer == snapshot([("get", "a"), ("get", "b"), ("get", "c")])
        assert inner == snapshot([("get", "b")])
        self.assert_unpatched()

    def test_other_thread(self):
        def target() -> None:
            caches["default"].get("thread")

        with snapshot_cache_ops() as snap:
            thread = threading.Thread(target=target)
            thread.start()
            thread.join()

        assert snap == snapshot([("get", "thread")])

    def test_unknown_instance_not_captured(self):
        other_instance = LocMemCache("unknown", {})
        with snapshot_cache_ops() as snap:
            other_instance.get("a")

        assert snap == snapshot([])

    def test_restores_methods(self):
        with snapshot_cache_ops():
            pass

        self.assert_unpatched()

    def test_restores_methods_on_exception(self):
        with pytest.raises(ValueError), snapshot_cache_ops():
            raise ValueError("boom")

        self.assert_unpatched()

    def assert_unpatched(self) -> None:
        for name in ("get", "get_many", "has_key", "incr_version"):
            assert name not in vars(caches["default"])
            assert LocMemCache.__dict__.get(name) is ORIGINAL_LOCMEM_METHODS.get(name)
            assert BaseCache.__dict__.get(name) is ORIGINAL_BASE_METHODS.get(name)

    @parametrize(
        "key,expected",
        [
            param(
                "bdfc9986-d461-4a5e-bf98-8688993abcfb",
                "#",
                id="uuid",
            ),
            param(
                "BDFC9986-D461-4A5E-BF98-8688993ABCFB",
                "#",
                id="uuid_upper",
            ),
            param(
                "01a2561b-a3b8-728f-8ff2-aed85592005c",
                "#",
                id="uuid_v7",
            ),
            param(
                "urn:uuid:bdfc9986-d461-4a5e-bf98-8688993abcfb",
                "urn:uuid:#",
                id="uuid_urn",
            ),
            param(
                "{bdfc9986-d461-4a5e-bf98-8688993abcfb}",
                "{#}",
                id="uuid_braces",
            ),
            param(
                "pagebdfc9986-d461-4a5e-bf98-8688993abcfb",
                "page#",
                id="uuid_after_hex_letter",
            ),
            param(
                "bdfc9986-d461-4a5e-bf98-8688993abcfbabc",
                "#abc",
                id="uuid_before_hex_letter",
            ),
            param(
                "v205b16a01-46c6-56dd-bd6e-c6dfb4a1427a",
                "v##",
                id="uuid_after_digit",
            ),
            param(
                "252535663902671451247752702393277136123",
                "#",
                id="uuid_int",
            ),
            param(
                "abc123abc123abc123abc123abc12345",
                "#",
                id="md5",
            ),
            param(
                "ABC123ABC123ABC123ABC123ABC12345",
                "#",
                id="md5_upper",
            ),
            param(
                "user_abc123abc123abc123abc123abc12345",
                "user_#",
                id="md5_after_underscore",
            ),
            param(
                "sha1:da39a3ee5e6b4b0d3255bfef95601890afd80709",
                "sha#:#",
                id="sha1",
            ),
            param(
                "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                "sha#:#",
                id="sha256",
            ),
            param(
                "user:123:profile",
                "user:#:profile",
                id="integer",
            ),
            param(
                "django.contrib.sessions.cacheabcdefghijklmnopqrstuvwxyz012345",
                "django.contrib.sessions.cache#",
                id="session_cache",
            ),
            param(
                "django.contrib.sessions.cached_dbabcdefghijklmnopqrstuvwxyz012345",
                "django.contrib.sessions.cached_db#",
                id="session_cached_db",
            ),
        ],
    )
    def test_clean_key(self, key: str, expected: str) -> None:
        with snapshot_cache_ops() as snap:
            cache.get(key)

        assert snap == [("get", expected)]


class SnapshotCacheOpsDatabaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("createcachetable", "cache_table", verbosity=0)

    def test_database_cache(self):
        db_cache = caches["db"]
        with snapshot_cache_ops(using="db") as snap:
            # DatabaseCache.get() calls get_many() internally.
            db_cache.set("a", 1)
            db_cache.get("a")
            db_cache.get_many(["a", "b"])
            db_cache.delete("a")

        assert snap == snapshot(
            [
                ("db", "set", "a"),
                ("db", "get", "a"),
                ("db", "get_many", ["a", "b"]),
                ("db", "delete", "a"),
            ]
        )
