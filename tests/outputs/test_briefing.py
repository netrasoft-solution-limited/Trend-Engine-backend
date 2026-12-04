"""The client brief and the content brief.

Mark's review asked for a brief that reaches a client-specific conclusion, with
clickable sources, what changed, why it matters, and specific actions. These
tests defend that shape — and the things that must never be in it: anything
unapproved, another client's advice, sponsored evidence, and internal scores.
"""
from __future__ import annotations

import io
import re
from datetime import UTC

import pytest
from django.utils import timezone

from apps.enrichment.llm.client import LLMClient
from apps.enrichment.tests.fakes import FakeTransport, respond
from apps.evidence.models import ContentItem
from apps.intelligence.models import Signal
from apps.outputs import briefing, content_brief, exports
from apps.outputs.content_brief import ContentBriefDraft, OutlineSection
from apps.outputs.exports.document import document_from_body
from apps.outputs.services import DraftingError
from apps.scoring import recommendations, signal_rank
from apps.scoring.models import Recommendation
from apps.scoring.tests import test_signal_rank as shared
from apps.tenancy.context import scoped

pytestmark = pytest.mark.django_db

evidence = shared.evidence
jarrow = shared.jarrow
sports_brand = shared.sports_brand


@pytest.fixture
def approved(jarrow, evidence):
    """SIG-3001 approved, with Jarrow's recommendation on it approved."""
    signal, claims = evidence
    ContentItem.objects.filter(external_id="glycinate").update(
        url="https://www.youtube.com/watch?v=abc"
    )
    claims["glycinate"].segment.start_seconds = 60.0
    claims["glycinate"].segment.save(update_fields=["start_seconds"])
    rec = shared.draft(jarrow, signal, **shared.grounded(claims))[0].recommendation
    with scoped(jarrow):
        recommendations.decide(rec, approve=True, actor_label="abu")
    Signal.objects.filter(pk=signal.pk).update(state=Signal.State.APPROVED)
    rec.refresh_from_db()
    return rec


def brief_for(organization):
    with scoped(organization):
        return briefing.sections_for_brief(organization)


def text_of(brief) -> str:
    return "\n\n".join(f"## {s['heading']}\n{s['text']}" for s in brief.sections)


# ── Only what was approved ──────────────────────────────────────────────────


def test_nothing_approved_is_refused_with_what_is_waiting(jarrow, evidence):
    signal, claims = evidence
    shared.draft(jarrow, signal, **shared.grounded(claims))

    with pytest.raises(DraftingError, match="1 recommendation"):
        brief_for(jarrow)


def test_an_approved_recommendation_on_an_unapproved_signal_is_not_enough(jarrow, approved):
    Signal.objects.filter(code="SIG-3001").update(state=Signal.State.IN_REVIEW)

    with pytest.raises(DraftingError, match="Nothing is approved"):
        brief_for(jarrow)


def test_another_clients_approved_advice_never_reaches_this_brief(jarrow, sports_brand, approved):
    with scoped(sports_brand):
        signal_rank.rank_for(sports_brand)

    with pytest.raises(DraftingError):
        brief_for(sports_brand)


# ── The shape Mark asked for ────────────────────────────────────────────────


def test_the_brief_says_what_changed_why_it_matters_and_what_to_do(jarrow, approved):
    brief = brief_for(jarrow)
    headings = [s["heading"] for s in brief.sections]
    body = text_of(brief)

    # Mark, 15 Nov: a decision summary first, the detail in appendices.
    assert headings[:3] == ["About this brief", "Decision summary",
                            "What changed since the last brief"]
    assert "A1. Magnesium becomes a choice by goal" in headings
    assert headings[-2:] == ["Appendix C: Coverage and method", "Appendix D: Sources"]
    assert "Next 14 days" in headings
    assert "What changed. Creators recommend magnesium forms by goal." in body
    assert f"Why it matters to {jarrow.name}. {approved.why_it_matters}" in body
    assert "Content/SEO: Publish a 'which magnesium for which goal' guide." in body
    assert "What this does not prove. Popularity is not efficacy" in body
    assert "Products concerned: MagMind, Magnesium Glycinate." in body
    assert brief.profile == "v1" and brief.developments == 1


def test_every_quote_links_to_the_moment_it_was_said(jarrow, approved):
    body = text_of(brief_for(jarrow))

    assert "[Episode glycinate](https://www.youtube.com/watch?v=abc&t=60s) at 1:00" in body
    assert "The speaker cites a study." in body


def test_disagreement_is_shown_not_dropped(jarrow, approved):
    body = text_of(brief_for(jarrow))

    assert "Where sources disagree:" in body
    assert "The magnesium form matters less than the dose" in body
    assert "1 item(s) disagree" in body


def test_no_internal_numbers_reach_the_client(jarrow, approved):
    """PRD §3.2: internal scores, vendors and models stay internal."""
    body = text_of(brief_for(jarrow)).lower()

    for internal in (
        "/100", "rank score", "fit score", "confidence", "domain score", "claude", "opus", "$"
    ):
        assert internal not in body, internal


def test_sponsored_claims_are_not_quoted(jarrow, approved, evidence):
    _, claims = evidence
    claims["threonate"].is_sponsored = True
    claims["threonate"].save(update_fields=["is_sponsored"])

    assert "L-threonate is the form people choose" not in text_of(brief_for(jarrow))


# ── Links survive every format ──────────────────────────────────────────────


@pytest.fixture
def linked_document():
    return document_from_body(
        title="Brief", type_label="Trend intelligence brief", organization_name="Jarrow",
        is_draft=False,
        body=[{
            "heading": "Evidence",
            "text": "· “Quote” — [An <episode>](https://x.test/v?a=1&t=60s) at 1:00.",
        }],
    )


def test_html_and_pdf_get_real_anchors_and_escaped_text(linked_document):
    html = exports.render(linked_document, "html").content.decode()

    assert '<a href="https://x.test/v?a=1&amp;t=60s">An &lt;episode&gt;</a>' in html


def test_markdown_keeps_markdown_links(linked_document):
    md = exports.render(linked_document, "markdown").content.decode()

    assert "[An <episode>](https://x.test/v?a=1&t=60s)" in md


def test_csv_writes_the_url_out(linked_document):
    csv = exports.render(linked_document, "csv").content.decode()

    assert "An <episode> (https://x.test/v?a=1&t=60s)" in csv


def test_word_gets_a_real_hyperlink(linked_document):
    from docx import Document

    opened = Document(io.BytesIO(exports.render(linked_document, "docx").content))
    targets = [r.target_ref for r in opened.part.rels.values() if "hyperlink" in r.reltype]

    assert targets == ["https://x.test/v?a=1&t=60s"]


def test_a_non_web_link_stays_text():
    html = exports.render(
        document_from_body(
            title="t", type_label="t", organization_name="o", is_draft=False,
            body=[{"heading": "h", "text": "[click](javascript:alert(1))"}],
        ),
        "html",
    ).content.decode()

    assert "<a href" not in html.split("<body>", 1)[1]


# ── The content brief ───────────────────────────────────────────────────────


def writing(**fields) -> LLMClient:
    defaults = dict(
        working_title="Magnesium glycinate vs L-threonate: choosing by goal",
        audience="older adults",
        core_question="Which magnesium should I take?",
        search_intent="Compare forms by goal",
        angle="Help readers choose by goal, not by hype.",
        outline=[],
        guardrails=["Do not say one form is best."],
    )
    draft = ContentBriefDraft(**{**defaults, **fields})
    return LLMClient(transport=FakeTransport([respond(draft)]))


def test_a_content_brief_needs_an_approved_recommendation(jarrow, evidence):
    signal, claims = evidence
    rec = shared.draft(jarrow, signal, **shared.grounded(claims))[0].recommendation

    with scoped(jarrow), pytest.raises(DraftingError, match="approved recommendation"):
        content_brief.sections_for(jarrow, rec, client=writing())


def test_a_content_brief_is_grounded_and_says_where_it_is_not(jarrow, approved, evidence):
    _, claims = evidence
    llm = writing(
        outline=[
            OutlineSection(heading="Why form matters", purpose="Set up the choice",
                           claim_ids=[claims["glycinate"].pk, 999_999]),
            OutlineSection(heading="What it costs", purpose="Price comparison", claim_ids=[]),
        ]
    )

    with scoped(jarrow):
        sections, title, profile = content_brief.sections_for(jarrow, approved, client=llm)
    body = {s["heading"]: s["text"] for s in sections}

    assert title.startswith("Magnesium glycinate vs")
    assert "· For: Older adults" in body["The brief"], "named as the profile names it"
    assert "· Products: MagMind, Magnesium Glycinate" in body["The brief"]
    assert "1. Why form matters — Set up the choice (draws on E1)" in body["Outline"]
    assert "2. What it costs — Price comparison (needs a source before drafting)" in body["Outline"]
    assert body["Evidence to use"].count("· E") == 1, "the invented claim number is gone"
    assert content_brief.ALWAYS in body["Claims guardrail"]
    assert profile == "v1"


# ── Wording a client actually reads ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("One small trial on sleep latency (C8), and thin data (C5).",
         "One small trial on sleep latency, and thin data."),
        ("Both forms are discussed (C5, C8).", "Both forms are discussed."),
        ("Nothing to strip here.", "Nothing to strip here."),
        ("Confidence is low (42/100), from two items.", "Confidence is low, from two items."),
    ],
)
def test_claim_numbers_are_removed_from_client_prose(written, read):
    """The rehearsal on 13 October found "(C8)" in a brief: an operator's
    citation, meaningless to the client."""
    assert briefing.client_facing(written) == read


def test_claim_numbers_never_reach_the_brief(jarrow, approved):
    approved.why_it_matters = "Jarrow sells both forms (C5, C8). Sleep is a priority."
    approved.save(update_fields=["why_it_matters"])

    body = text_of(brief_for(jarrow))

    assert "(C5" not in body and "C8" not in body
    assert "Jarrow sells both forms. Sleep is a priority." in body


def test_a_single_day_and_a_name_ending_in_s_read_naturally(jarrow, approved):
    from apps.tenancy.context import operator_scope

    with operator_scope():
        jarrow.name = "Jarrow Formulas"
        jarrow.save(update_fields=["name"])
    sections = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}

    assert "Jarrow Formulas' profile" in sections["Appendix C: Coverage and method"]
    about = sections["About this brief"]
    assert re.search(r" on \d{1,2} [A-Z][a-z]+ \d{4}", about) and "between" not in about


def test_the_recommendation_prompt_states_evidence_strength_in_words(jarrow, evidence):
    """Found in the 13 October rehearsal: a limits paragraph quoting "(42/100)",
    because the model had been shown the number."""
    signal, claims = evidence
    _, transport = shared.draft(jarrow, signal, **shared.grounded(claims))

    sent = transport.calls[0]["messages"][0]["content"]
    assert "/100" not in sent
    assert "1 claim(s) cite a study; 1 claim(s) disagree" in sent


# ── Never call an unmeasured development a trend (Mark, 19 Oct) ─────────────


def test_each_development_states_its_status(jarrow, approved):
    Signal.objects.filter(code="SIG-3001").update(maturity=Signal.Maturity.RECURRING)

    brief = brief_for(jarrow)
    body = text_of(brief)

    assert "Status. Recurring discussion: raised in more than one week" in body
    assert "· Status: Recurring discussion." in brief.sections[1]["text"]


def test_the_recommendation_prompt_carries_the_status_and_the_rule(jarrow, evidence):
    signal, claims = evidence
    Signal.objects.filter(pk=signal.pk).update(maturity=Signal.Maturity.WATCH)
    signal.refresh_from_db()

    _, transport = shared.draft(jarrow, signal, **shared.grounded(claims))

    call = transport.calls[0]
    assert "Status: Watch item." in call["messages"][0]["content"]
    assert "do not call it rising" in str(call["system"])


# ── The full content package (Mark, 20 Oct) ─────────────────────────────────


def test_the_content_package_carries_every_piece_labelled_as_a_draft(jarrow, approved, evidence):
    from apps.evidence.models import Observation
    from apps.intelligence.models import SignalObservation
    from apps.outputs.content_brief import FAQ

    _, claims = evidence
    reddit = Observation.objects.create(
        url="https://www.reddit.com/r/Supplements/x", title="Which magnesium for sleep?",
        source_type="reddit", observed_at="2026-10-20", published_at="2026-10-08",
        excerpt="Shopper cannot reconcile label numbers", entered_by="abu",
    )
    SignalObservation.objects.create(signal=approved.signal, observation=reddit, added_by="abu")
    llm = writing(
        outline=[OutlineSection(heading="Start with the question", purpose="Hook",
                                claim_ids=[claims["glycinate"].pk],
                                observation_ids=[reddit.pk, 777_777])],
        sab_specialty="A registered dietitian",
        article_draft="If the numbers on a magnesium label confuse you, you are not alone.",
        faqs=[FAQ(product="MagMind", question="How do they differ?", answer="Compare the panels."),
              FAQ(product="Some Rival Product", question="Q?", answer="A.")],
        video_script="Why magnesium labels look confusing.",
        email_subject="Which magnesium?", email_body="A label guide.",
        email_button="Read the guide",
        social_posts=["Label numbers make no sense? You are not alone."],
        ai_questions=["Which magnesium is best for sleep?"],
        what_to_measure=["Article visits", "Email clicks"],
    )

    with scoped(jarrow):
        sections, _, _ = content_brief.sections_for(jarrow, approved, client=llm)
    body = {s["heading"].split(":")[0]: s["text"] for s in sections}

    assert "draws on E1, E2" in body["Outline"], "the invented observation number is gone"
    assert "Which magnesium for sleep?" in body["Evidence to use"]
    assert content_brief.DRAFT_LABEL.format(client=jarrow.name) in body["Article draft"]
    assert "MagMind: How do they differ?" in body["Product-page FAQ drafts"]
    assert "Some Rival Product" not in body["Product-page FAQ drafts"]
    assert "Subject: Which magnesium?" in body["Email draft"]
    for heading in ("Short video script", "Social posts", "AI questions to win",
                    "What to measure", "Suggested Science Advisory Board specialty"):
        assert heading in body, heading


def test_an_observation_line_names_the_kind_of_figure(db):
    from apps.evidence.models import Observation

    o = Observation(
        url="https://www.tiktok.com/x", title="Spermidine listing", source_type="tiktok_shop",
        observed_at=__import__("datetime").date(2026, 10, 20), metric_kind="lifetime_shop_sales",
        metric_value=4600, metric_label="4.6K items sold", is_ad=True, entered_by="abu",
    )

    line = briefing.observation_line(o)

    assert "4.6K items sold (global lifetime items sold)" in line
    assert "Labelled: advertisement." in line


# ── The delivered portfolio shape (Mark, 20 Oct) ────────────────────────────


def test_the_family_map_assigns_every_listing_and_marks_the_featured_family(jarrow, approved):
    from apps.clients.models import ClientAsset

    with scoped(jarrow):
        ClientAsset.objects.filter(name="MagMind").update(family="Sleep & Mood")
        ClientAsset.objects.filter(name="Magnesium Glycinate").update(family="Minerals")
        ClientAsset.objects.create(
            organization=jarrow, profile=ClientAsset.objects.get(name="MagMind").profile,
            name="Saccharomyces Boulardii", terms=["boulardii"], family="Gut & Digestion",
        )

    sections = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}

    family = sections["Appendix B: The full portfolio"]
    assert "Each of the 3 listings" in family
    assert "| Sleep & Mood | 1 | Featured story | MagMind |" in family
    assert "| Gut & Digestion | 1 | Monitoring | Saccharomyces Boulardii |" in family
    assert "3 listings mapped" in sections["Decision summary"]


def test_sources_are_numbered_once_and_cited_inline(jarrow, approved):
    from apps.evidence.models import Observation
    from apps.intelligence.models import SignalObservation

    reddit = Observation.objects.create(
        url="https://www.reddit.com/r/Supplements/x", title="Which magnesium for sleep?",
        source_type="reddit", observed_at="2026-10-20", published_at="2026-10-08",
        excerpt="Shopper cannot reconcile label numbers", is_brand_content=True,
        entered_by="abu",
    )
    SignalObservation.objects.create(signal=approved.signal, observation=reddit, added_by="abu")

    brief = brief_for(jarrow)
    sections = {s["heading"]: s["text"] for s in brief.sections}
    sources = sections["Appendix D: Sources"].splitlines()[1:]
    numbers = [re.match(r"· \[(\d+)\]", line).group(1) for line in sources]

    assert numbers == [str(n) for n in range(1, len(sources) + 1)]
    reddit_line = next(line for line in sources if "reddit.com" in line)
    n = re.match(r"· \[(\d+)\]", reddit_line).group(1)
    assert "8 Oct 2026" in reddit_line and "brand content" in reddit_line.lower()
    assert "Shopper cannot reconcile label numbers" in text_of(brief)
    assert f"[{n}]" in sections["A1. Magnesium becomes a choice by goal"]
    assert "1 Reddit" in sections["Appendix C: Coverage and method"]


def test_outline_numbers_hold_when_a_later_section_adds_a_claim(jarrow, approved, evidence):
    from apps.evidence.models import Observation
    from apps.intelligence.models import SignalObservation

    _, claims = evidence
    reddit = Observation.objects.create(
        url="https://www.reddit.com/r/Supplements/x", title="Which magnesium for sleep?",
        source_type="reddit", observed_at="2026-10-20", entered_by="abu",
    )
    SignalObservation.objects.create(signal=approved.signal, observation=reddit, added_by="abu")
    first, second = claims["glycinate"].pk, claims["threonate"].pk
    llm = writing(outline=[
        OutlineSection(heading="Open", purpose="Hook", claim_ids=[first],
                       observation_ids=[reddit.pk]),
        OutlineSection(heading="Compare", purpose="Explain", claim_ids=[second]),
    ])

    with scoped(jarrow):
        sections, _, _ = content_brief.sections_for(jarrow, approved, client=llm)
    body = {s["heading"].split(":")[0]: s["text"] for s in sections}

    assert "Open — Hook (draws on E1, E3)" in body["Outline"]
    assert "E3. " in body["Evidence to use"] and "reddit.com" in body["Evidence to use"]
    assert "[1]" not in body["Evidence to use"], "E-numbers only, no source numbers"


def test_a_story_carries_its_content_plan_and_says_which_version(jarrow, approved):
    from apps.outputs import services
    from apps.outputs.models import OutputType

    with scoped(jarrow):
        services.draft(
            jarrow, type=OutputType.CONTENT_BRIEF, title="Which magnesium?", actor_label="abu",
            recommendation=approved,
            sections=[
                {"heading": "The brief", "text": "· Working title: Which magnesium for you?"},
                {"heading": "Outline", "text": "· 1. Open — Hook (draws on E1, E2)"},
                {"heading": "Suggested Science Advisory Board specialty",
                 "text": "A registered dietitian."},
                {"heading": "Short video script", "text": "Labels confuse."},
                {"heading": "Product-page FAQ drafts",
                 "text": "Draft label.\n\nMagMind: How do they differ?\n· Compare panels."},
            ],
        )

    story = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}[
        "A1. Magnesium becomes a choice by goal"
    ]

    assert (
        "From content package v1 (a draft, not yet approved): “Which magnesium for you?”"
    ) in story
    assert "Suggested Science Advisory Board specialty. A registered dietitian." in story
    assert "Article plan:\n· 1. Open — Hook\n" in story, "package-local E-numbers dropped"
    assert "All the ways to use it: product-page FAQs and a short video." in story
    assert "MagMind: How do they differ?" in story


def test_a_story_without_a_package_has_no_content_plan(jarrow, approved):
    assert "The content plan" not in text_of(brief_for(jarrow))


def test_an_observation_with_no_public_page_names_where_it_came_from(db):
    from apps.evidence.models import Observation

    o = Observation(
        url="", title="spermidine", source_type="search_estimate",
        observed_at=__import__("datetime").date(2026, 10, 20),
        metric_kind="rolling_monthly_search_estimate", metric_value=14800, query="spermidine",
        provider="Keyword data", geography="US", period="12-month average",
        provenance="Pure Play opportunity brief [2]", entered_by="abu",
    )

    assert "spermidine (no public link; Pure Play opportunity brief, source 2)" in (
        briefing.observation_line(o)
    )
    assert "](" not in briefing.observation_line(o)


def test_an_analyst_led_story_says_so_and_cites_its_observations(jarrow, evidence, monkeypatch):
    # The observations are dated 1–9 Oct: brief as of 20 Oct, so they are current.
    from datetime import date

    monkeypatch.setattr(briefing, "_today", lambda: date(2026, 10, 20))

    from apps.evidence.models import Observation
    from apps.intelligence import review
    from apps.scoring.recommendations import ProposedAction

    found = [
        Observation.objects.create(
            url=f"https://www.reddit.com/r/x/{d}", title="Which magnesium for sleep?",
            source_type="reddit", observed_at=date(2026, 10, 20), published_at=date(2026, 10, d),
            excerpt="Shopper asks about magnesium glycinate", entered_by="abu",
        )
        for d in (1, 9)
    ] + [Observation.objects.create(
        url="https://jarrow.com/products/x", title="Product page", source_type="catalogue",
        observed_at=date(2026, 10, 20), entered_by="abu",
    )]
    signal, _ = review.start_from_observations(
        title="Choosing a magnesium", statement="Shoppers ask which form to take.",
        observation_ids=[o.pk for o in found], actor_label="abu",
    )
    rec = shared.draft(jarrow, signal, why_it_matters="Labels confuse shoppers.",
                       limits="Targeted examples.", products=["Magnesium Glycinate"],
                       actions=[ProposedAction(owner="Content/SEO", action="Write a label guide.",
                                               success_measure="Visits.", claim_ids=[],
                                               observation_ids=[found[0].pk])],
                       )[0].recommendation
    with scoped(jarrow):
        recommendations.decide(rec, approve=True, actor_label="abu")
    Signal.objects.filter(pk=signal.pk).update(state=Signal.State.APPROVED)

    sections = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}
    story = sections["A1. Choosing a magnesium"]

    assert "Status. Recurring discussion" in story
    assert "an analyst-led story from 3 observation(s), 2 independent event(s)" in story
    assert "[1]" in story and "[2]" in story
    sections = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}
    assert "No automatically collected item is cited" in sections["Appendix C: Coverage and method"]
    assert "checked 20 Oct 2026 — [Product page]" in sections["Appendix D: Sources"]
    assert "between 1 October and 9 October 2026" in sections["About this brief"], (
        "a checked date does not stretch the window"
    )



def test_the_package_never_asks_for_an_invented_expert_voice():
    rules = content_brief.INSTRUCTIONS

    assert "expert's voice" not in rules
    assert "never the first person" in rules and "endorses the brand" in rules


def test_an_invented_experience_is_flagged_for_the_reviewer_not_rewritten(jarrow, approved):
    llm = writing(article_draft="Few questions come up as often in my conversations about "
                                "protein. Recommended by doctors everywhere.",
                  email_body="The guide has been reviewed by our specialist.")

    with scoped(jarrow):
        sections, _, _ = content_brief.sections_for(jarrow, approved, client=llm)

    assert sections[0]["heading"] == "Review flags"
    assert "“in my conversations”" in sections[0]["text"]
    assert "“Recommended by doctors”" in sections[0]["text"]
    assert "Email draft: “has been reviewed by”" in sections[0]["text"]
    article = next(s for s in sections if s["heading"].startswith("Article draft"))
    assert "in my conversations" in article["text"], "flagged, never silently rewritten"


def test_a_neutral_package_carries_no_flags(jarrow, approved):
    with scoped(jarrow):
        sections, _, _ = content_brief.sections_for(
            jarrow, approved, client=writing(article_draft="Bloating has many causes.")
        )

    assert all(s["heading"] != "Review flags" for s in sections)



def test_the_brief_states_its_window_and_labels_older_collected_material(jarrow, approved):
    from datetime import timedelta

    from django.utils import timezone

    ContentItem.objects.filter(external_id="glycinate").update(
        published_at=timezone.now() - timedelta(days=120)
    )

    sections = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}

    method = sections["Appendix C: Coverage and method"]
    assert "(the rolling 30 days to the date of this brief)" in method
    story = sections["A1. Magnesium becomes a choice by goal"]
    assert "Older material: published" in story and "before the 30-day window" in story


def test_another_documents_reference_numbers_are_not_carried_over():
    """Imported rows carried the October report's own "[25]" (Mark, 30 Oct)."""
    assert briefing.own_words("Some reviews disclose free product. [25]") == (
        "Some reviews disclose free product."
    )
    assert briefing.own_words("Opportunity Brief, Oct 2026 [2]", keep_as="source") == (
        "Opportunity Brief, Oct 2026, source 2"
    )


def test_a_collected_start_time_is_not_doubled():
    from apps.evidence.models import ContentItem

    item = ContentItem(url="https://www.youtube.com/watch?v=abc&t=423s")
    assert item.link_at(138) == "https://www.youtube.com/watch?v=abc&t=138s"
    assert item.clean_url == "https://www.youtube.com/watch?v=abc"


# ── Mark's 15 Nov review ────────────────────────────────────────────────────


def test_a_status_shows_its_periods_counts_and_change(jarrow, approved):
    """'For anything labelled measured rising, show the current and baseline
    periods, comparable counts and the resulting change.'"""
    from datetime import datetime

    Signal.objects.filter(code="SIG-3001").update(
        maturity=Signal.Maturity.MEASURED_TREND,
        scored_at=datetime(2026, 11, 15, 6, 0, tzinfo=UTC),
        baseline={"weekly_items": [12, 6, 5, 4, 5, 3], "covered_streak": 6},
    )

    body = text_of(brief_for(jarrow))

    assert "Current week (9 Nov–15 Nov): 12 item(s)." in body
    assert "Baseline (12 Oct–8 Nov): 5.0 a week, from 5, 4, 5, 6 item(s)" in body
    assert "Change: +140%." in body


def test_a_story_whose_text_claims_a_trend_its_status_lacks_is_refused(jarrow, approved):
    """NMN and D3/K2 had a recurring-discussion status and narrative calling
    them rising (Mark, 15 Nov). The brief now refuses until the text is fixed."""
    Signal.objects.filter(code="SIG-3001").update(maturity=Signal.Maturity.RECURRING)
    with scoped(jarrow):
        Recommendation.objects.filter(pk=approved.pk).update(
            why_it_matters="Interest in magnesium forms is a rising trend among older adults."
        )

    refused = "SIG-3001 .recurring discussion. says 'a rising trend'"
    with pytest.raises(DraftingError, match=refused):
        brief_for(jarrow)


def test_trend_words_are_allowed_only_for_a_measured_trend():
    from apps.scoring.recommendations import status_conflicts

    text = {"why_it_matters": "Growing interest in glycinate; muscle growth claims; "
                              "Google Trends shows it. This trend brief notes it.",
            "actions": []}

    assert status_conflicts(text, Signal.Maturity.RECURRING) == ["Growing interest"]
    assert status_conflicts(text, Signal.Maturity.MEASURED_TREND) == []


def test_a_hand_marked_advert_leaves_the_story_everywhere(jarrow, approved, evidence):
    """The Timeline gummies post was an advert in the memo and evidence in the
    trend brief (Mark, 15 Nov). One mark now reaches both."""
    from apps.evidence.models import Observation

    _, claims = evidence
    item = claims["threonate"].content_item
    Observation.objects.create(
        url="https://example.com/t", title="Promo", source_type="tiktok",
        observed_at=timezone.localdate(), entered_by="abu", is_ad=True,
        provenance=f"Collected automatically: item {item.pk}; claim C{claims['threonate'].pk}",
    )

    with scoped(jarrow):
        from apps.publication.generate import generate

        sections = generate(jarrow, "trend_brief").sections

    claims["threonate"].refresh_from_db()
    assert claims["threonate"].is_sponsored
    # Shown only where sources are listed as not counted, with the reason
    # (Mark, 2 Dec), never as evidence.
    text = "\n".join(s["text"] for s in sections)
    lines = [line for line in text.splitlines() if "L-threonate is the form people choose" in line]
    assert lines and all("[promotional: marked advertising by hand" in line for line in lines)


def test_a_podcast_quote_is_chosen_before_a_second_from_another_channel(jarrow, approved):
    sources = briefing.OrderedDict()
    supporting, _ = briefing._evidence(approved.signal, sources)
    channels = [obj.platform for (kind, _), obj in sources.items() if kind == "item"]

    assert supporting and channels[0] == "podcast"


def test_the_method_reports_podcast_coverage_from_the_records(jarrow, approved):
    method = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}[
        "Appendix C: Coverage and method"
    ]

    assert "Podcasts: 3 episode(s) published in the window from 1 show(s) were collected" in method
    assert "episode(s) are quoted in this brief" in method


def test_a_corrected_transcription_shows_in_brackets_and_says_so(jarrow, approved, evidence):
    """YouTube's captions turned "ETH Zurich" into "echol polytenique federal
    deozan" (15 Nov). The quote stays verbatim on the claim; outputs show the
    correction in brackets with a note."""
    from apps.enrichment.corrections import CorrectionError, correct_quote
    from apps.evidence.models import Observation

    _, claims = evidence
    claim = claims["glycinate"]
    copy = Observation.objects.create(
        url="https://example.com/c", title="Copy", source_type="youtube",
        observed_at=timezone.localdate(), entered_by="abu",
        excerpt=f"Dr A: “{claim.quote}”",
        provenance=f"Collected automatically: item 1; claim C{claim.pk}",
    )

    correct_quote(claim, wrong="older adults", right="adults over 65", actor_label="abu")
    with pytest.raises(CorrectionError):
        correct_quote(claim, wrong="not in it", right="x", actor_label="abu")

    claim.refresh_from_db()
    copy.refresh_from_db()
    body = text_of(brief_for(jarrow))
    assert claim.quote.endswith("older adults"), "the verbatim quote is kept"
    assert "improves sleep in [adults over 65]" in body
    assert "Transcription corrected in brackets." in body
    assert "[adults over 65]" in copy.excerpt and "corrected in brackets" in copy.limitations


def test_denying_a_trend_is_not_claiming_one():
    from apps.scoring.recommendations import status_conflicts

    text = {"why_it_matters": "This is a recurring discussion, not a measured trend. It isn't "
                              "a rising trend yet, rather than a trend it is a theme.",
            "actions": []}

    assert status_conflicts(text, Signal.Maturity.RECURRING) == []
    assert status_conflicts({"why_it_matters": "A rising trend.", "actions": []},
                            Signal.Maturity.RECURRING) == ["A rising trend"]


def test_the_lead_quote_names_the_story_and_hype_comes_last(jarrow, approved, evidence):
    from types import SimpleNamespace

    signal, _ = evidence
    item = SimpleNamespace(platform="tiktok")
    on_topic = SimpleNamespace(quote="Magnesium glycinate before bed helped my sleep",
                               text="", subject="", is_cited=False, content_item=item)
    hype = SimpleNamespace(quote="This magnesium will wipe out your stress instantly",
                           text="", subject="", is_cited=False, content_item=item)

    assert briefing.quote_quality(on_topic, signal) > briefing.quote_quality(hype, signal)


def test_a_quote_naming_the_subject_only_in_a_list_is_not_shown_as_evidence():
    from types import SimpleNamespace

    signal = SimpleNamespace(
        title="Probiotics: mixed evidence and strain specificity versus bold bloating claims")
    listed = SimpleNamespace(quote="I’ve tried B-complex, probiotics, zinc, L-glutamine, iron "
                                   "bisglycinate, digestive enzymes and all, but nothing has "
                                   "given me lasting relief.", text="")
    about = SimpleNamespace(quote="Two probiotics from the same species can act very "
                                  "differently, so look for the exact strain.", text="")

    assert briefing.named_only_in_a_list(listed, signal)
    assert not briefing.named_only_in_a_list(about, signal)


def test_a_short_capitalised_name_in_the_title_is_a_story_key():
    from types import SimpleNamespace

    signal = SimpleNamespace(title="NAC promoted for liver, inflammation and mucus")
    assert "nac" in briefing._story_keys(signal)


def test_pictographs_are_removed_from_exported_titles():
    title = "I won't age (SAVE THIS) \U0001F9EC - #3"
    assert briefing._label(title) == "I won't age (SAVE THIS) - #3"


def test_what_changed_is_measured_against_the_version_sent_not_one_only_exported(jarrow,
                                                                                 approved):
    """Mark, 2 Dec: "What changed" compared with an internal draft from the same
    day, not the prior client report. Rendering is not sending."""
    from apps.operations.models import AuditEvent
    from apps.outputs import services
    from apps.outputs.models import ExportArtifact

    with scoped(jarrow):
        sent = services.draft(jarrow, type="trend_brief", title="Brief, 21 Nov",
                              sections=[{"heading": "Old story", "text": "Status. Watch: x."}],
                              actor_label="abu")
        AuditEvent.objects.create(
            kind=AuditEvent.Kind.EXPORT, actor_realm=AuditEvent.Realm.OPERATOR,
            actor_label="abu", organization=jarrow,
            message=f"Sent Brief, 21 Nov v{sent.number} for review to mark@example.com",
            context={"output_id": sent.output_id, "version": sent.number},
        )
        internal = services.draft(jarrow, type="trend_brief", title="Brief, 21 Nov",
                                  sections=[{"heading": "Draft only", "text": "x"}],
                                  actor_label="abu")
        ExportArtifact.objects.create(organization=jarrow, version=internal, format="pdf",
                                      filename="x.pdf", sha256="0" * 64)

        assert briefing.last_sent_version(jarrow, "trend_brief") == sent
        changed = {s["heading"]: s["text"] for s in brief_for(jarrow).sections}[
            "What changed since the last brief"]

    assert "No longer featured: Old story." in changed
