"""Who is speaking (Mark, 2 Dec): an Oxford Healthspan account was counted as
independent, and the lead ergothioneine example promoted LOSOKI. Neither had a
paid-partnership tag. Only a source classified independent counts."""
from __future__ import annotations

import pytest
from django.utils import timezone

from apps.enrichment import promotion, source_class
from apps.enrichment.llm.client import LLMUnavailable
from apps.enrichment.models import Claim
from apps.evidence.models import ContentItem, ContentSegment, Observation, SourceClass
from apps.sources.models import Source

pytestmark = pytest.mark.django_db


def _item(n: int, *, creator: str, title: str, description: str = "") -> ContentItem:
    source = Source.objects.get_or_create(name="Social", route=Source.Route.PODCAST)[0]
    item = ContentItem.objects.create(
        source=source, external_id=f"x{n}", title=title, creator=creator,
        description=description, content_hash=f"h{n}",
    )
    segment = ContentSegment.objects.create(
        content_item=item, ordinal=0, text=title, start_char=0, end_char=len(title))
    Claim.objects.create(content_item=item, segment=segment, kind="effect", text=title,
                         quote=title, subject="spermidine")
    return item


def _answer(verdicts):
    def ask(lines, transport=None):
        return {v["ref"]: source_class.Verdict(**v) for v in verdicts}
    return ask


def test_a_brand_account_without_an_ad_tag_is_not_independent(monkeypatch):
    brand = _item(1, creator="vitaglow_co", title="10x more spermidine from wheat germ?")
    person = _item(2, creator="dr_jane", title="What the spermidine trials found")
    monkeypatch.setattr(source_class, "_ask", _answer([
        {"ref": f"I{brand.pk}", "source_class": "brand_owned",
         "reason": "Vitaglow sells spermidine supplements."},
        {"ref": f"I{person.pk}", "source_class": "independent", "reason": "No product named."},
    ]))

    result = source_class.classify()
    promotion.reclassify()

    brand.refresh_from_db()
    assert brand.source_class == SourceClass.BRAND_OWNED and brand.source_class_by == "model"
    assert result.by_class == {"brand_owned": 1, "independent": 1}
    assert Claim.objects.get(content_item=brand).is_sponsored
    assert not Claim.objects.get(content_item=person).is_sponsored


def test_a_promotion_mark_decides_by_rule_without_asking(monkeypatch):
    item = _item(3, creator="someone", title="My routine", description="use code SAVE10")
    monkeypatch.setattr(source_class, "_ask", _answer([]))

    source_class.classify()

    item.refresh_from_db()
    assert item.source_class == SourceClass.PROMOTIONAL and item.source_class_by == "rule"


def test_uncertain_is_not_counted():
    item = _item(4, creator="vita_daily", title="Ergothioneine for healthy aging")
    item.source_class, item.source_class_reason = SourceClass.UNCERTAIN, "may be a seller"
    item.source_class_by = "model"
    item.save()

    promotion.reclassify()

    assert Claim.objects.get(content_item=item).is_sponsored


def test_a_source_the_model_skipped_stays_unclassified_for_the_next_pass(monkeypatch):
    item = _item(5, creator="x", title="Spermidine")
    monkeypatch.setattr(source_class, "_ask", _answer([]))

    source_class.classify()

    item.refresh_from_db()
    assert item.source_class == ""


def test_no_model_means_nothing_is_guessed(monkeypatch):
    item = _item(6, creator="x", title="Spermidine")

    def down(lines, transport=None):
        raise LLMUnavailable("down")
    monkeypatch.setattr(source_class, "_ask", down)

    result = source_class.classify()

    item.refresh_from_db()
    assert item.source_class == "" and result.failures


def test_an_operator_decision_is_final_and_returns_the_item_to_the_count(monkeypatch):
    item = _item(7, creator="vita_daily", title="Ergothioneine")
    item.source_class, item.source_class_by = SourceClass.UNCERTAIN, "model"
    item.save()
    promotion.reclassify()

    source_class.decide(item, "independent", reason="A dietitian; sells nothing.",
                        actor_label="abu")
    promotion.reclassify()
    monkeypatch.setattr(source_class, "_ask", _answer([]))
    source_class.classify()

    item.refresh_from_db()
    assert item.source_class == SourceClass.INDEPENDENT and item.source_class_by == "abu"
    assert not Claim.objects.get(content_item=item).is_sponsored


def test_a_collected_observation_takes_its_items_class(monkeypatch):
    item = _item(8, creator="valeriearya4", title="LOSOKI Ergothioneine antioxidant support")
    observation = Observation.objects.create(
        url="https://www.tiktok.com/@valeriearya4/video/1", title="LOSOKI", source_type="tiktok",
        observed_at=timezone.localdate(), entered_by="system",
        provenance=f"Collected automatically: item {item.pk}",
    )
    monkeypatch.setattr(source_class, "_ask", _answer([
        {"ref": f"I{item.pk}", "source_class": "promotional",
         "reason": "Features the LOSOKI brand by name."},
    ]))

    source_class.classify()

    observation.refresh_from_db()
    assert observation.source_class == SourceClass.PROMOTIONAL
    assert "source uncertain" not in observation.labels


def test_a_known_brand_account_is_brand_owned_by_rule_however_educational(monkeypatch):
    item = _item(9, creator="@oxfordhealthspan",
                 title="10x more spermidine from wheat germ? There's more to the story")
    monkeypatch.setattr(source_class, "_ask", _answer([
        {"ref": f"I{item.pk}", "source_class": "independent", "reason": "educational"}]))

    source_class.classify()

    item.refresh_from_db()
    assert item.source_class == SourceClass.BRAND_OWNED and item.source_class_by == "rule"
    assert "oxfordhealthspan" in item.source_class_reason


def test_a_short_brand_name_must_be_the_whole_handle():
    assert source_class._brand_account("seed") == "seed"
    assert source_class._brand_account("@seedlings_mum") == ""


def test_a_reddit_community_is_not_read_as_the_posters_account():
    source = Source.objects.create(name="Reddit", route=Source.Route.SOCIAL,
                                   config={"platform": "reddit"})
    item = ContentItem.objects.create(source=source, external_id="r1", title="Is that true?",
                                      creator="MTHFR", content_hash="r1")

    line = source_class._item_line(item)

    assert "a member posting in the community r/MTHFR" in line
    assert "account: MTHFR" not in line


def test_a_reddit_user_feed_is_still_an_account():
    source = Source.objects.create(name="Reddit users", route=Source.Route.SOCIAL,
                                   config={"platform": "reddit"})
    item = ContentItem.objects.create(source=source, external_id="r2", title="We sell NMN",
                                      creator="u/NoveraBioUS", content_hash="r2")

    assert "account: u/NoveraBioUS" in source_class._item_line(item)
