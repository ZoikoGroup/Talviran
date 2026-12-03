"""G06 ("bind claims and numeric values to evidence") regression coverage
for app.modules.ai_gateway.validation. Before this, validate_response only
checked that a [N] citation marker was IN RANGE - a response could cite a
real evidence item and still state a number that item never contained, and
validation would pass. These tests exercise the added numeric-claim check
directly (no DB/provider needed - validate_response is a pure function).
"""

from app.modules.ai_gateway.validation import validate_response


def test_citation_with_matching_numbers_passes() -> None:
    # Modeled on a real exported dossier's risk-metrics paragraph - every
    # number in the text is actually present in the evidence item it cites.
    text = (
        "Based on observed market-derived yields, the gilt has a modified "
        "duration of 7.6070 years, a Macaulay duration of 7.8036 years, a "
        "DV01 of 0.0710 GBP per basis point, and a convexity of 69.0361. [1]"
    )
    item_values = (
        {
            "modified_duration": 7.6070,
            "macaulay_duration": 7.8036,
            "dv01": 0.0710,
            "convexity": 69.0361,
        },
    )
    result = validate_response(text, evidence_item_count=1, item_values=item_values)
    assert result.is_valid
    assert result.failure_reasons == []


def test_rounding_to_four_decimal_places_still_passes() -> None:
    # The grounding instruction explicitly tells the model to round to 4
    # decimal places - a faithful rounding of a real value must never fail.
    text = "The yield at that time was 5.3682%. [1]"
    item_values = ({"yield_pct": 5.368222},)
    result = validate_response(text, evidence_item_count=1, item_values=item_values)
    assert result.is_valid


def test_hallucinated_number_near_a_valid_citation_fails() -> None:
    # The citation index [1] is perfectly in range - the old check alone
    # would have passed this. The number itself is simply wrong.
    text = "The yield at that time was 9.9999%. [1]"
    item_values = ({"yield_pct": 5.368222},)
    result = validate_response(text, evidence_item_count=1, item_values=item_values)
    assert not result.is_valid
    assert any("numeric claim" in reason for reason in result.failure_reasons)


def test_number_attributed_to_the_wrong_citation_fails() -> None:
    # A real value, but claimed against an item that doesn't contain it -
    # citing the wrong evidence item for a real number is still unsupported.
    text = "Item one says 93.191 GBP. [1] Item two says 7.6070 years. [2]"
    item_values = (
        {"clean_price": 93.191},
        {"something_else": 1.2345},
    )
    result = validate_response(text, evidence_item_count=2, item_values=item_values)
    assert not result.is_valid
    assert any("7.6070" in reason for reason in result.failure_reasons)


def test_bare_integers_are_never_checked() -> None:
    # Dates/years/list markers are not evidence "values" in practice -
    # checking them would mostly produce false positives, so they're
    # deliberately out of scope (only decimal numbers are checked).
    text = "First issued on 27 February 2003, redeeming in 2036. [1]"
    item_values = ({"coupon_rate": 4.25},)
    result = validate_response(text, evidence_item_count=1, item_values=item_values)
    assert result.is_valid


def test_no_item_values_supplied_skips_the_check_entirely() -> None:
    # Backward compatible: a caller that doesn't pass item_values (e.g. an
    # existing eval-suite case) gets the old citation/perimeter-only
    # behavior, not a spurious failure.
    text = "The yield was 9.9999%. [1]"
    result = validate_response(text, evidence_item_count=1)
    assert result.is_valid


def test_out_of_range_citation_is_still_caught_by_the_existing_check() -> None:
    text = "Some claim. [5]"
    item_values = ({"x": 1.0},)
    result = validate_response(text, evidence_item_count=1, item_values=item_values)
    assert not result.is_valid
    assert any("do not exist" in reason for reason in result.failure_reasons)
