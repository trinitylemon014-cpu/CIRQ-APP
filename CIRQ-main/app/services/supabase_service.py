"""Thin data-access helpers over the Supabase (PostgREST) client.

All queries run server-side with the service-role key, so every route must do its own
authorization. Row Level Security in schema.sql is a second layer that protects data if the
anon key is ever used directly.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
from flask import current_app, g, has_request_context, request
from supabase import create_client
from supabase.lib.client_options import SyncClientOptions
from app.extensions import db


_RETRYABLE_ERRORS = (httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError)


class RetryingHttpxClient(httpx.Client):
    """Use HTTP/1.1 and retry transient request failures for Supabase calls."""

    def request(self, method, url, *args, **kwargs):
        for attempt in range(3):
            try:
                return super().request(method, url, *args, **kwargs)
            except _RETRYABLE_ERRORS:
                if attempt == 2:
                    raise
                time.sleep(0.1 * (attempt + 1))


def make_client(url, key):
    http_client = RetryingHttpxClient(http2=False, timeout=100)
    options = SyncClientOptions(storage_client_timeout=100, httpx_client=http_client)
    return create_client(url, key, options=options)


# ---------------------------------------------------------------- speed helpers
# Every Supabase call is a network trip, so a page that makes 40 of them one after another is slow. Two fixes live here:
#   request_cache(): a per-request memory (GET requests only) so the same lookup is never repeated within one page.
#   parallel(): runs independent lookups at the same time, so the page waits for the slowest one, not the sum.
_tls = threading.local()
_pools = (ThreadPoolExecutor(max_workers=24, thread_name_prefix="cirq-par1"),     # level 1: called from a request thread
          ThreadPoolExecutor(max_workers=24, thread_name_prefix="cirq-par2"))     # level 2: called from inside a level-1 task


def request_cache():
    """A dict that lives as long as this GET request (shared with parallel tasks), or None when caching is unsafe (POST etc.)."""
    shared = getattr(_tls, "cache", None)
    if shared is not None:
        return shared
    if has_request_context() and request.method in ("GET", "HEAD"):
        return request.environ.setdefault("cirq.cache", {})
    return None


def parallel(*fns):
    """Run independent callables at the same time; returns their results in the same order. Exceptions propagate.
    Each callable runs with the app context and the logged-in user, and shares this request's cache.
    Only call it for lookups that don't depend on each other."""
    if len(fns) < 2:
        return [fn() for fn in fns]
    depth = getattr(_tls, "depth", 0)
    if depth >= 2:                                   # already two levels deep: just run them in turn
        return [fn() for fn in fns]
    app, cache, user = current_app._get_current_object(), request_cache(), g.get("user")

    def run(fn):
        _tls.cache, _tls.depth = cache, depth + 1
        try:
            with app.app_context():
                g.user = user
                return fn()
        finally:
            _tls.cache, _tls.depth = None, 0

    futures = [_pools[depth].submit(run, fn) for fn in fns[1:]]
    try:
        first = fns[0]()                             # one task runs right here, in the request thread
    finally:
        results = []
        for f in futures:
            try:
                results.append(f.result())
            except Exception as exc:                 # keep waiting for the rest, raise the first error afterwards
                results.append(exc)
    for r in results:
        if isinstance(r, Exception):
            raise r
    return [first] + results


def background(fn):
    """Start `fn` right now in the shared worker pool and return a Future (or None when that isn't possible).
    Use it for a lookup the page will need LATER (like the nav badges): it then runs while the view is doing its own work,
    instead of after it. The task runs with the app context and shares this request's cache. Call .result() when you need it."""
    if not has_request_context():
        return None
    depth = getattr(_tls, "depth", 0)
    if depth >= 2:
        return None
    app, cache = current_app._get_current_object(), request_cache()

    def run():
        _tls.cache, _tls.depth = cache, depth + 1
        try:
            with app.app_context():
                return fn()
        finally:
            _tls.cache, _tls.depth = None, 0

    return _pools[depth].submit(run)


_ttl_store = {}
_ttl_lock = threading.Lock()


def ttl_cache(key, seconds, fn):
    """Keep fn()'s answer in this worker's memory for `seconds`. For data every student sees the same (leaderboards), where
    being up to a minute old is fine and re-reading thousands of rows on every page view is not. Never used in tests."""
    if seconds <= 0 or current_app.testing:
        return fn()
    now = time.monotonic()
    hit = _ttl_store.get(key)
    if hit and now - hit[0] < seconds:
        return hit[1]
    value = fn()
    with _ttl_lock:
        _ttl_store[key] = (now, value)
    return value


def _filter(q, eq):
    """eq filters; None means IS NULL (PostgREST would otherwise match the text 'None')."""
    for k, v in eq.items():
        q = q.is_(k, "null") if v is None else q.eq(k, v)
    return q


def select(table, cols="*", order=None, desc=True, limit=None, **eq):
    q = _filter(db().table(table).select(cols), eq)
    if order:
        q = q.order(order, desc=desc)
    if limit:
        q = q.limit(limit)
    return q.execute().data or []


def get(table, cols="*", **eq):
    rows = select(table, cols, limit=1, **eq)
    return rows[0] if rows else None


def insert(table, row):
    res = db().table(table).insert(row).execute()
    return (res.data or [None])[0]


def update(table, values, **eq):
    return _filter(db().table(table).update(values), eq).execute().data or []


def delete(table, **eq):
    return _filter(db().table(table).delete(), eq).execute().data or []


def upsert(table, row, on_conflict=None):
    q = db().table(table).upsert(row, on_conflict=on_conflict) if on_conflict else db().table(table).upsert(row)
    return (q.execute().data or [None])[0]


def count(table, **eq):
    return _filter(db().table(table).select("*", count="exact"), eq).limit(1).execute().count or 0


def in_(table, col, values, cols="*", chunk=80):
    """`col IN (values)`. Long lists are split into several requests so the URL never exceeds proxy limits."""
    values = list({v for v in values if v is not None})
    out = []
    for i in range(0, len(values), chunk):
        out += db().table(table).select(cols).in_(col, values[i:i + chunk]).execute().data or []
    return out


def by_id(table, ids, cols="*"):
    return {r["id"]: r for r in in_(table, "id", ids, cols)}
