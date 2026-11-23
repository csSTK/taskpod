"""Structured planning questions and answers (BUILD_SPEC 10.5). No Postgres needed."""

import json

import pytest

from taskpod.db.repo import compose_prompt
from taskpod.questions import (InvalidAnswers, Option, answers_from_form, encode_answers, format_round,
                               parse_questions)

MAPS = {"id": "maps-app", "question": "Which maps app?", "context": "First deliverable.",
        "options": [{"label": "Google Maps", "detail": "Everywhere.", "recommended": True},
                    {"label": "Apple Maps on iOS"}]}
CONTACT = {"id": "contact", "question": "Which User-Agent contact?", "options": []}
RAW = json.dumps([MAPS, CONTACT])


def test_parses_question_objects():
    maps, contact = parse_questions(RAW)
    assert (maps.id, maps.question, maps.context) == ("maps-app", "Which maps app?", "First deliverable.")
    assert maps.options == (Option("Google Maps", "Everywhere.", True), Option("Apple Maps on iOS"))
    assert maps.has_recommended
    assert (contact.id, contact.options, contact.has_recommended) == ("contact", (), False)


def test_plain_strings_from_older_runners_become_free_text_questions():
    questions = parse_questions('["Which PDF?", "Which format?"]')
    assert [(q.id, q.question, q.options) for q in questions] == [("q1", "Which PDF?", ()), ("q2", "Which format?", ())]
    assert [q.question for q in parse_questions("not json at all")] == ["not json at all"]
    assert parse_questions(None) == [] and parse_questions("") == []


def test_parsing_is_lenient_and_bounded():
    raw = json.dumps([
        {"id": "Same ID!", "question": "A?", "options": [
            {"label": "x", "recommended": True}, {"label": "y", "recommended": True}, {"label": "x"}, "z", 5]},
        {"id": "same-id", "question": "B?"},
        {"question": ""},           # no text: dropped
        {"id": "c", "title": "C?"},  # `title` is accepted for `question`
        42,
    ] + [f"Q{i}?" for i in range(30)])
    questions = parse_questions(raw)
    a, b, c, n = questions[:4]
    assert a.id == "same-id" and b.id == "q2"  # duplicate ids get a positional one
    assert [o.label for o in a.options] == ["x", "y", "z"]  # duplicates and non-text dropped
    assert [o.recommended for o in a.options] == [True, False, False]  # only the first stays recommended
    assert (c.id, c.question) == ("c", "C?")
    assert n.question == "42"
    assert len(questions) <= 20


def test_encode_answers_checks_every_question():
    questions = parse_questions(RAW)
    stored = json.loads(encode_answers(questions, [
        {"id": "contact", "note": "  TRANSIT_CONTACT, required "},
        {"id": "maps-app", "choice": "Google Maps", "note": ""},
    ]))
    assert stored == [{"id": "maps-app", "choice": "Google Maps", "note": ""},
                      {"id": "contact", "choice": None, "note": "TRANSIT_CONTACT, required"}]

    for answers, message in [
        ([{"id": "maps-app", "choice": "Google Maps"}], "'contact' has no answer"),
        ([{"id": "maps-app", "choice": "Bing"}, {"id": "contact", "note": "x"}], "not an option"),
        ([{"id": "maps-app"}, {"id": "contact", "note": "x"}], "needs an option or your own answer"),
        ([{"id": "nope", "note": "x"}], "no question 'nope'"),
        ([{"id": "contact", "note": "x"}, {"id": "contact", "note": "y"}], "answered twice"),
    ]:
        with pytest.raises(InvalidAnswers, match=message):
            encode_answers(questions, answers)
    with pytest.raises(InvalidAnswers, match="no questions"):
        encode_answers([], [])


def test_answers_from_form_fields():
    questions = parse_questions(RAW)
    form = {"choice-maps-app": "1", "note-maps-app": "only on iPhone", "choice-contact": "", "note-contact": "a URL"}
    assert answers_from_form(questions, form) == [
        {"id": "maps-app", "choice": "Apple Maps on iOS", "note": "only on iPhone"},
        {"id": "contact", "choice": None, "note": "a URL"},
    ]
    # "other", an out-of-range index or a missing field mean "no option chosen"
    for value in ("other", "7", None):
        assert answers_from_form(questions, {"choice-maps-app": value})[0]["choice"] is None


def test_structured_round_reaches_the_prompt_per_question():
    answers = encode_answers(parse_questions(RAW), [
        {"id": "maps-app", "choice": "Google Maps", "note": "with the date"},
        {"id": "contact", "note": "TRANSIT_CONTACT"},
    ])
    assert format_round(RAW, answers) == [
        "1. Which maps app?", "   Answer: Google Maps. Note: with the date",
        "2. Which User-Agent contact?", "   Answer: TRANSIT_CONTACT",
    ]
    prompt = compose_prompt("Plan transit.", [(RAW, answers)])
    assert prompt.index("## Clarifications") < prompt.index("### Round 1") < prompt.index("1. Which maps app?")


def test_plain_text_rounds_keep_the_old_format():
    assert format_round('["Which PDF?"]', " The invoice. ") == [
        "Questions:", "- Which PDF?", "", "Answers:", "The invoice."]
