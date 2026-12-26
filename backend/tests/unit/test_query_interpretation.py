"""ai_gateway/query_interpretation.py: the prompt the model gets and the
closed shape its reply must have."""

import datetime as dt

from app.modules.ai_gateway.query_interpretation import (
    MAX_HISTORY_MESSAGES,
    Turn,
    build_prompt,
    looks_like_follow_up,
    parse_question,
    recent_turns,
    same_question,
)


def test_a_well_formed_reply_gives_the_question() -> None:
    assert parse_question('{"question": "What is the latest closing price of MSFT?"}') == (
        "What is the latest closing price of MSFT?"
    )
    # Models often wrap JSON in a code fence or a sentence.
    assert parse_question('```json\n{"question": "What is GBP/USD?"}\n```') == "What is GBP/USD?"


def test_anything_but_the_closed_shape_is_no_question() -> None:
    for raw in (
        "",
        "The price of AAPL was 354.05",  # an answer, not JSON
        '{"question": null}',
        '{"question": 42}',
        '{"answer": "AAPL"}',
        '["What is AAPL?"]',
        '{"question": "a"}',  # too short
        '{"question": "' + "x" * 400 + '"}',  # too long
        '{"question": "line one\\nline two"}',  # multi-line
        "{not json}",
    ):
        assert parse_question(raw) is None, raw


def test_follow_ups_are_recognised_and_standalone_questions_are_not() -> None:
    for message in ("and MSFT?", "what about last month?", "what was it in 2025",
                    "compare it with the 2030 gilt", "same for the US", "MSFT?"):
        assert looks_like_follow_up(message), message
    for message in ("what is the latest closing price of AAPL",
                    "show the UK yield curve today",
                    "how is accrued interest calculated for gilts",
                    # A threshold, not a back-reference (2026-12-25 E2E).
                    "Did AAPL close above 340 every day from 1 December 2026 to "
                    "24 December 2026?",
                    "Did the 10-year gilt yield stay above 4.5% from 1 May to 5 May 2026?"):
        assert not looks_like_follow_up(message), message
    assert looks_like_follow_up("what is the duration of the gilt above")


def test_history_is_trimmed_to_recent_readable_turns() -> None:
    stored = [("user", f"question {i}") for i in range(10)]
    stored.append(("assistant", 'AAPL closed at 354.05.\n\n<!--METADATA\n{"facts": 1}\n-->'))
    turns = recent_turns(stored)
    assert len(turns) == MAX_HISTORY_MESSAGES
    assert turns[-1] == Turn(role="assistant", text="AAPL closed at 354.05.")
    assert recent_turns([("USER", "hi")]) == [Turn(role="user", text="hi")]
    long_turn = recent_turns([("assistant", "y" * 2000)])[0].text
    assert len(long_turn) < 500 and long_turn.endswith("...")


def test_the_prompt_carries_today_the_history_and_the_message() -> None:
    prompt = build_prompt(
        message="and MSFT?",
        history=[
            Turn("user", "what did AAPL close at"),
            Turn("assistant", "AAPL closed at 354.05."),
        ],
        today=dt.date(2026, 12, 10),
    )
    assert "Today is 2026-12-10." in prompt
    assert "User: what did AAPL close at" in prompt
    assert "Talvrin: AAPL closed at 354.05." in prompt
    assert prompt.endswith("Latest message: and MSFT?")
    assert "Do not answer the question" in prompt


def test_a_rewrite_that_only_changes_case_or_punctuation_is_the_same_question() -> None:
    assert same_question("what is talvrin?", "What is Talvrin")
    assert not same_question("and MSFT?", "What is the latest closing price of MSFT?")
