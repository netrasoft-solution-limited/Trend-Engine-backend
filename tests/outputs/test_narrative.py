"""Prose for the briefs, held to the brief's own sources (Mark, 20 Nov)."""
from apps.enrichment.llm.client import LLMClient
from apps.enrichment.tests.fakes import FakeTransport, respond
from apps.outputs import narrative

SECTIONS = [
    {"heading": "Decision summary", "text": "1. Magnesium story"},
    {"heading": "A1. Magnesium becomes a choice by goal",
     "text": "Status. Recurring discussion.\\n· “Glycinate before bed” — Dr A [1]\\n· Dr B [2]"},
    {"heading": "Appendix D: Sources", "text": "· [1] x\\n· [2] y\\n· [3] z"},
]
ITEMS = [("A1. Magnesium becomes a choice by goal", "Magnesium becomes a choice by goal",
          "recurring")]


def test_only_cited_sentences_from_the_items_own_sources_survive():
    text = ("Creators choose magnesium by goal [1]. Glycinate is a rising trend [2]. "
            "It cures insomnia. A study shows more [3]. Review the glycinate page [R].")

    kept = narrative.checked(text, {"1", "2"}, "recurring")

    assert kept == "Creators choose magnesium by goal [1]. Review the glycinate page."


def test_the_prose_is_placed_at_the_top_and_in_its_story(db, settings):
    settings.LLM_PER_CALL_MAX_USD = "1.00"  # the drafting tier's ceiling, as on production
    transport = FakeTransport([respond(narrative.Narrative(
        summary="Magnesium is chosen by goal [1]. Nobody knows why.",
        items=[narrative.Paragraph(index=1, text="People pick glycinate for sleep [1].")],
    ))])

    written = narrative.write(SECTIONS, items=ITEMS, client=LLMClient(transport=transport))
    sections = narrative.apply(SECTIONS, written, ITEMS, summary_heading="Decision summary")

    assert sections[0]["text"].startswith("Magnesium is chosen by goal [1].\n\n1.")
    assert "Nobody knows why" not in sections[0]["text"]
    assert sections[1]["text"].startswith("In brief. People pick glycinate for sleep [1].")


def test_without_a_model_the_brief_is_unchanged(db):
    assert narrative.apply(SECTIONS, None, ITEMS, summary_heading="Decision summary") == SECTIONS


def test_a_sentence_calling_older_sources_recent_is_dropped():
    """Mark, 2 Dec: the protein narrative said "this month" of 6–8 Oct sources."""
    text = ("Protein targets dominated discussion this month [1, 2]. "
            "Creators in early October set protein targets by body weight [1].")

    kept = narrative.checked(text, {"1", "2"}, older={"1"})

    assert kept == "Creators in early October set protein targets by body weight [1]."


def test_older_sources_are_read_from_the_sources_list():
    from datetime import date

    sections = [{"heading": "Appendix D: Sources", "text": (
        "Sources cited:\n· [1] 6 Oct 2026 — [A](https://a) — TikTok.\n"
        "· [2] 20 Nov 2026 — [B](https://b) — YouTube.")}]

    assert narrative.older_sources(sections, date(2026, 11, 3)) == {"1"}


def test_a_sentence_resting_on_a_source_the_brief_does_not_count_is_dropped():
    sections = [{"heading": "A6. Cold-season immune support", "text": (
        "The evidence:\n· “Being immunosuppressed means…” — @drinflammation. [43]\n\n"
        "Brand-owned, promotional and uncertain sources (shown, not counted as independent "
        "evidence):\n· “This will wipe out your sickness” — @drewtownsel. [50] [uncertain]")}]
    shown_only = narrative.not_counted_sources(sections)

    text = narrative.checked(
        "A creator says a formula wipes out sickness [50]. A clinician disagrees [43].",
        {"43", "50"}, not_counted=shown_only)

    assert shown_only == {"50"}
    assert text == "A clinician disagrees [43]."


def test_a_source_counted_elsewhere_in_the_brief_may_be_cited():
    sections = [
        {"heading": "A1. One", "text": "The evidence:\n· “x” [7]"},
        {"heading": "A2. Two", "text": "Brand-owned, promotional and uncertain sources "
                                      "(shown, not counted):\n· “y” [7] [promotional]"},
    ]
    assert narrative.not_counted_sources(sections) == set()
