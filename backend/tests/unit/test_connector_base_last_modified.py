"""Plan item 2.5: a source's Last-Modified header, read exactly or not at
all (market/connectors/base.py::last_modified)."""

import datetime as dt

from app.modules.market.connectors.base import last_modified


def test_reads_the_header_as_utc() -> None:
    # The Bank of England curve file's header, as served on 25 Dec 2026.
    assert last_modified({"last-modified": "Fri, 18 Dec 2026 11:45:52 GMT"}) == dt.datetime(
        2026, 12, 18, 11, 45, 52, tzinfo=dt.UTC
    )


def test_missing_or_unreadable_is_none() -> None:
    assert last_modified({}) is None
    assert last_modified({"last-modified": "yesterday"}) is None
    assert last_modified({"last-modified": ""}) is None
