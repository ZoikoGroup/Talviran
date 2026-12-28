"""2026-12-25 E2E (D2): the scheduled refresh back-fills the days an
outage missed, instead of only ever taking the newest few dates.

Runs the worker's real ingest functions against real captured feeds
served through a mock transport: the BoE's current-month curve file
(1-14 Sep 2026), a trimmed copy of the BoE archive (August 2026 rows of
"GLC Nominal daily data_2025 to present.xlsx", fetched 2026-12-25), and
the US Treasury's 2026 par curve feed (to 21 Oct 2026).
"""

import datetime as dt
from collections import Counter
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market import backfill
from app.modules.market.connectors.boe_yield_curve.client import (
    ARCHIVE_ZIP_URL,
    YIELD_CURVE_ZIP_URL,
)
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    curve_point_subject_id,
)
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    treasury_curve_point_subject_id,
)
from app.modules.rights.models import RightsGrant, RightsProfile
from scripts import _connector_registry as registry
from scripts.seed_dev import US_TREASURY_YIELD_CURVE_RIGHTS_PROFILE_CODE

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
_REAL_CLIENT = httpx.AsyncClient


def _serve(
    monkeypatch: pytest.MonkeyPatch, routes: dict[str, tuple[str, str]]
) -> Counter[str]:
    """Answers each URL with a fixture file; counts the requests."""
    requests: Counter[str] = Counter()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url).split("?")[0]
        requests[url] += 1
        name, content_type = routes[url]
        return httpx.Response(
            200, content=(_FIXTURES / name).read_bytes(),
            headers={"content-type": content_type},
        )

    def client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        return _REAL_CLIENT(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return requests


async def _allow_store(session: AsyncSession, code: str) -> None:
    profile = RightsProfile(code=code, status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(RightsGrant(rights_profile_id=profile.id, action="store", permission_state="ALLOW"))
    await session.commit()


async def test_missed_gilt_curve_days_come_from_the_archive_only_when_missing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _allow_store(db_session, registry.BOE_CURVE_RIGHTS_PROFILE_CODE)
    zip_type = "application/x-zip-compressed"
    requests = _serve(monkeypatch, {
        YIELD_CURVE_ZIP_URL: ("boe_yield_curve_latest.zip", zip_type),
        ARCHIVE_ZIP_URL: ("boe_yield_curve_archive_2026-08.zip", zip_type),
    })
    since = dt.date(2026, 8, 27)

    report = await registry.ingest_boe_curve_live(
        db_session, recent_dates=1, backfill_since=since
    )
    assert report.problems == []
    held = await backfill.held_value_dates(
        db_session, metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE, since=since,
        subject_id=curve_point_subject_id(Decimal(10)),
    )
    # 27 and 28 Aug from the archive (31 Aug was a bank holiday, so not
    # expected); every September day from the current-month file.
    assert sorted(held) == [dt.date(2026, 8, 27), dt.date(2026, 8, 28)] + [
        dt.date(2026, 9, d) for d in (1, 2, 3, 4, 7, 8, 9, 10, 11, 14)
    ]
    assert requests[ARCHIVE_ZIP_URL] == 1

    # Nothing missed any more: the 39 MB archive is not fetched again, and
    # only the newest date is re-read.
    again = await registry.ingest_boe_curve_live(
        db_session, recent_dates=1, backfill_since=since
    )
    assert requests[ARCHIVE_ZIP_URL] == 1
    assert again.ingested == 80  # one date, every tenor


async def test_without_backfill_the_dev_path_still_takes_only_the_newest_date(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _allow_store(db_session, registry.BOE_CURVE_RIGHTS_PROFILE_CODE)
    requests = _serve(monkeypatch, {
        YIELD_CURVE_ZIP_URL: ("boe_yield_curve_latest.zip", "application/x-zip-compressed"),
    })
    await registry.ingest_boe_curve_live(db_session)
    held = await backfill.held_value_dates(
        db_session, metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE, since=dt.date(2026, 1, 1),
        subject_id=curve_point_subject_id(Decimal(10)),
    )
    assert held == {dt.date(2026, 9, 14)}
    assert ARCHIVE_ZIP_URL not in requests


async def test_a_us_curve_gap_is_filled_and_held_days_are_not_re_read(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _allow_store(db_session, US_TREASURY_YIELD_CURVE_RIGHTS_PROFILE_CODE)
    url = (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
    )
    _serve(monkeypatch, {url: ("treasury_yield_curve_2026.xml", "text/xml")})
    anchor = treasury_curve_point_subject_id("BC_10YEAR")

    # Before the outage: only the newest date was taken.
    await registry.ingest_treasury_curve_pilot(db_session, recent_dates=1)
    since = dt.date(2026, 10, 8)
    held = await backfill.held_value_dates(
        db_session, metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE, since=since, subject_id=anchor
    )
    assert held == {dt.date(2026, 10, 21)}

    report = await registry.ingest_treasury_curve_pilot(
        db_session, recent_dates=2, backfill_since=since
    )
    assert report.problems == []
    held = await backfill.held_value_dates(
        db_session, metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE, since=since, subject_id=anchor
    )
    # Every published day from 8 Oct; 12 Oct (Columbus Day) is not in the
    # feed and is not filled in.
    assert sorted(held) == [
        dt.date(2026, 10, d) for d in (8, 9, 13, 14, 15, 16, 19, 20, 21)
    ]
