from __future__ import annotations

import contextvars
import re
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Generator, Iterable
from contextlib import contextmanager
from functools import wraps
from typing import Any, Final, TypeAlias

import sql_impressao
from django.core.cache import DEFAULT_CACHE_ALIAS, caches
from django.core.cache.backends.base import BaseCache
from django.core.signals import request_started
from django.db import DEFAULT_DB_ALIAS, connections, reset_queries
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import logger as sql_logger
from django.test.testcases import DatabaseOperationForbidden  # type: ignore[attr-defined]


@contextmanager
def snapshot_queries(
    *,
    using: str | Iterable[str] = "__all__",
    fingerprint: bool = True,
) -> Generator[list[str | tuple[str, str]]]:
    if isinstance(using, str):
        if using == "__all__":
            aliases = list(connections)
        else:
            aliases = [using]
    else:
        aliases = list(dict.fromkeys(using))

    queries: list[tuple[str, str]] = []
    record: list[str | tuple[str, str]] = []
    # State management copied from Django’s CaptureQueriesContext. Setup is
    # inside the try, so state is restored if it fails partway, such as for
    # an invalid alias.
    force_debug_cursors: list[tuple[BaseDatabaseWrapper, bool]] = []
    reset_queries_disconnected = False
    try:
        for alias in aliases:
            connection = connections[alias]
            force_debug_cursors.append((connection, connection.force_debug_cursor))
            connection.force_debug_cursor = True
            try:
                connection.ensure_connection()
            except DatabaseOperationForbidden:
                # The test case does not allow this database, so no queries
                # can run on it anyway.
                pass

        reset_queries_disconnected = request_started.disconnect(reset_queries)

        with _capture_debug_logged_queries(aliases, queries):
            yield record
    finally:
        if reset_queries_disconnected:
            request_started.connect(reset_queries)

        for connection, force_debug_cursor in force_debug_cursors:
            connection.force_debug_cursor = force_debug_cursor

    queries_by_alias = defaultdict(list)
    for alias, sql in queries:
        queries_by_alias[alias].append(sql)
    formatted_queries_by_alias = {}
    for alias in aliases:
        if alias not in queries_by_alias:
            continue

        if fingerprint:
            # Use sql_impressao to format the SQL queries
            formatted_queries_by_alias[alias] = deque(
                sql_impressao.fingerprint_many(
                    queries_by_alias[alias],
                    dialect=vendor_to_dialect.get(connections[alias].vendor, "generic"),
                )
            )
        else:
            # If not fingerprinting, just use the raw SQL queries
            formatted_queries_by_alias[alias] = deque(queries_by_alias[alias])

    for alias, _ in queries:
        entry = formatted_queries_by_alias[alias].popleft()
        if alias != DEFAULT_DB_ALIAS:
            entry = (alias, entry)
        record.append(entry)


@contextmanager
def _capture_debug_logged_queries(
    aliases: list[str], queries: list[tuple[str, str]]
) -> Generator[None]:
    """
    Wrap the debug() method of Django’s logger to intercept calls and capture
    the logged SQL queries.

    This is done instead of using a custom logging filter to avoid modifying
    the global logger configuration and to avoid adding logs to test output.
    """
    alias_set = set(aliases)
    original_debug = sql_logger.debug

    def debug_wrapper(*args: Any, extra: Any = None, **kwargs: Any) -> Any:
        if isinstance(extra, dict) and "alias" in extra and "sql" in extra:
            alias = extra["alias"]
            sql = extra["sql"]
            if alias in alias_set:
                queries.append((alias, sql))
        return original_debug(*args, extra=extra, **kwargs)

    sql_logger.debug = debug_wrapper  # type: ignore[method-assign]

    try:
        yield
    finally:
        sql_logger.debug = original_debug  # type: ignore[method-assign]


# Map Django database backend 'vendor' strings to sqlparser dialects
# (They’re all the same right now…)
vendor_to_dialect = {
    "postgresql": "postgresql",
    "mysql": "mysql",
    "oracle": "oracle",
    "sqlite": "sqlite",
}

_CacheOp: TypeAlias = "tuple[str, str | list[str]] | tuple[str, str, str | list[str]]"

# Cache methods to capture, mapped to the name of their key parameter, or
# None for methods that take no key.
_CACHE_METHODS: Final[dict[str, str | None]] = {
    "add": "key",
    "clear": None,
    "decr": "key",
    "decr_version": "key",
    "delete": "key",
    "delete_many": "keys",
    "get": "key",
    "get_many": "keys",
    "get_or_set": "key",
    "has_key": "key",
    "incr": "key",
    "incr_version": "key",
    "set": "key",
    "set_many": "data",
    "touch": "key",
}

_MISSING: Final = object()


@contextmanager
def snapshot_cache_ops(
    *,
    using: str | Iterable[str] = "__all__",
) -> Generator[list[_CacheOp]]:
    if isinstance(using, str):
        if using == "__all__":
            aliases = list(caches)
        else:
            aliases = [using]
    else:
        aliases = list(dict.fromkeys(using))

    # Resolve all caches before patching, so an invalid alias fails cleanly.
    cache_aliases: dict[int, str] = {id(caches[alias]): alias for alias in aliases}
    classes = list(dict.fromkeys(type(caches[alias]) for alias in aliases))

    record: list[_CacheOp] = []
    # Per-invocation flag tracking when we are inside a captured cache method,
    # to avoid capturing internal calls, such as get_many() calling get().
    in_cache_call: contextvars.ContextVar[bool] = contextvars.ContextVar(
        "in_cache_call", default=False
    )

    def get_alias(cache: BaseCache) -> str | None:
        try:
            return cache_aliases[id(cache)]
        except KeyError:
            pass
        # Instance created by another thread. Use the private per-thread
        # storage to avoid creating new cache instances.
        connections = caches._connections  # type: ignore[attr-defined]
        for alias in aliases:
            if getattr(connections, alias, None) is cache:
                return alias
        return None

    def wrap(name: str, param: str | None, func: Callable[..., Any]) -> Any:
        @wraps(func)
        def wrapper(self: BaseCache, *args: Any, **kwargs: Any) -> Any:
            if in_cache_call.get():
                return func(self, *args, **kwargs)
            alias = get_alias(self)
            if alias is None:
                return func(self, *args, **kwargs)

            keys: str | list[str]
            if param is None:
                keys = []
            else:
                if args:
                    value = args[0]
                elif param in kwargs:
                    value = kwargs[param]
                else:
                    # Let the method raise its TypeError.
                    return func(self, *args, **kwargs)

                if param == "key":
                    keys = _clean_cache_key(value)
                else:
                    if param == "keys" and not isinstance(value, Collection):
                        # Materialize one-shot iterables, so we can read them.
                        value = list(value)
                        if args:
                            args = (value, *args[1:])
                        else:
                            kwargs[param] = value
                    keys = sorted(_clean_cache_key(k) for k in value)

            if name == "get_or_set":
                args, kwargs = _wrap_get_or_set_default(args, kwargs, in_cache_call)

            if alias == DEFAULT_CACHE_ALIAS:
                record.append((name, keys))
            else:
                record.append((alias, name, keys))

            token = in_cache_call.set(True)
            try:
                return func(self, *args, **kwargs)
            finally:
                in_cache_call.reset(token)

        return wrapper

    # Patch classes rather than instances, so that the per-thread cache
    # instances that Django creates in other threads are also captured.
    originals: list[tuple[type[BaseCache], str, Any]] = []
    try:
        for cls in classes:
            for name, param in _CACHE_METHODS.items():
                originals.append((cls, name, cls.__dict__.get(name, _MISSING)))
                setattr(cls, name, wrap(name, param, getattr(cls, name)))

        yield record
    finally:
        for cls, name, original in reversed(originals):
            if original is _MISSING:
                delattr(cls, name)
            else:
                setattr(cls, name, original)


_CACHE_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"""
    # Django session keys for 'cache' and 'cached_db' backends
    (?<=django\.contrib\.sessions\.cache)[0-9a-z]{32}\b
    | (?<=django\.contrib\.sessions\.cached_db)[0-9a-z]{32}\b
    # UUIDs - no boundaries needed, as the hyphenated format is distinctive
    | [0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}
    # Hex hashes, such as MD5, SHA-1, and SHA-256, plus unhyphenated UUIDs
    | (?<![0-9a-f])[0-9a-f]{32,}(?![0-9a-f])
    # Integers directly before a UUID, stopping where the UUID starts
    | \d+?(?=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})
    # Integers
    | \d+
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _clean_cache_key(key: Any) -> str:
    return _CACHE_KEY_RE.sub("#", str(key))


def _wrap_get_or_set_default(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    in_cache_call: contextvars.ContextVar[bool],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """
    Wrap a callable default for get_or_set() so that cache operations it
    makes are captured.
    """
    default = args[1] if len(args) >= 2 else kwargs.get("default")
    if not callable(default):
        return args, kwargs

    @wraps(default)
    def wrapped_default() -> Any:
        token = in_cache_call.set(False)
        try:
            return default()
        finally:
            in_cache_call.reset(token)

    if len(args) >= 2:
        args = (args[0], wrapped_default, *args[2:])
    else:
        kwargs = {**kwargs, "default": wrapped_default}
    return args, kwargs
