"""Parsing for FedInvest's price CSV, kept apart from the HTTP flow so it is
testable against the captured file (tests/fixtures/fedinvest_prices_2026-12-07.csv).

Real shape, read off the live export on 2026-12-08 - no header row, eight
columns:

    CUSIP, security type, rate, maturity date, call date, buy, sell, end of day
    91282CJP7,MARKET BASED NOTE,0.04375,12/15/2026,,0.000000,100.000000,100.000000

- rate is a fraction (0.04375 = 4.375%), stored here as a percentage.
- dates are MM/DD/YYYY; the call date is usually empty.
- prices are per 100 of face value and clean (a Note maturing a week later
  is 100.000000, not 100 plus five months' accrued interest).
- buy is 0.000000 for many rows; end of day is the price this module keeps.
- types seen: MARKET BASED BILL / NOTE / BOND / FRN, and TIPS.

Never coerces or guesses (DATA-002): a row that can't be read becomes a
RecordIssue for that row alone.
"""

import csv
import datetime as dt
import io
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

_COLUMNS = 8
_TYPE_PREFIX = "MARKET BASED "


@dataclass(frozen=True)
class TreasuryPriceCandidate:
    cusip: str
    #: "Note", "Bond", "Bill", "FRN" or "TIPS" - the same words the
    #: Treasury reference terms use (treasury_securities/mapping.py).
    security_type: str
    coupon_rate_pct: Decimal
    maturity_date: dt.date
    price_date: dt.date
    end_of_day_price: Decimal
    buy_price: Decimal | None
    sell_price: Decimal | None


@dataclass(frozen=True)
class RecordIssue:
    raw_cusip: str | None
    reason: str


def _security_type(raw: str) -> str:
    text = raw.strip().upper()
    if text.startswith(_TYPE_PREFIX):
        text = text[len(_TYPE_PREFIX) :]
    return {"NOTE": "Note", "BOND": "Bond", "BILL": "Bill"}.get(text, text)


def _price(raw: str) -> Decimal | None:
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        return None
    return value if value > 0 else None


def parse_prices(
    csv_text: str, *, price_date: dt.date
) -> list[TreasuryPriceCandidate | RecordIssue]:
    results: list[TreasuryPriceCandidate | RecordIssue] = []
    for row in csv.reader(io.StringIO(csv_text)):
        if not row or not any(cell.strip() for cell in row):
            continue
        cusip = row[0].strip() or None
        if len(row) != _COLUMNS:
            results.append(RecordIssue(cusip, f"expected {_COLUMNS} columns, got {len(row)}"))
            continue
        end_of_day = _price(row[7])
        if end_of_day is None:
            results.append(RecordIssue(cusip, f"no end-of-day price ({row[7].strip()!r})"))
            continue
        try:
            rate = Decimal(row[2].strip()) * 100
            maturity = dt.datetime.strptime(row[3].strip(), "%m/%d/%Y").date()
        except (InvalidOperation, ValueError) as exc:
            results.append(RecordIssue(cusip, f"unreadable rate or maturity: {exc}"))
            continue
        if cusip is None or len(cusip) != 9:
            results.append(RecordIssue(cusip, "CUSIP is not 9 characters"))
            continue
        results.append(
            TreasuryPriceCandidate(
                cusip=cusip,
                security_type=_security_type(row[1]),
                coupon_rate_pct=rate.normalize() if rate else Decimal(0),
                maturity_date=maturity,
                price_date=price_date,
                end_of_day_price=end_of_day,
                buy_price=_price(row[5]),
                sell_price=_price(row[6]),
            )
        )
    return results
