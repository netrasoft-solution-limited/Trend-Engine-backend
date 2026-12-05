"""Who is speaking: brand-owned, promotional, independent or uncertain.

Mark, 2 Dec: "An Oxford Healthspan account was counted as independent, and the
lead ergothioneine example promotes LOSOKI. A missing paid-partnership flag does
not make a source independent. Classify each source as brand-owned,
promotional, independent or uncertain, then recalculate corroboration."

Decided in this order, and the first answer stands:

  1. an operator's decision (never overwritten by a later pass);
  2. a hand mark on an observation collected from the item (advertising →
     promotional, brand content → brand-owned);
  3. the promotion pattern in the item's own words (#ad, "use my code", …);
  4. the model, reading the account name, title and caption, which says
     brand-owned when the account sells the product, promotional when a person
     pushes a named product, independent only when neither shows, and
     uncertain when it cannot tell.

Only INDEPENDENT counts. `promotion.reclassify` carries every other class to
the item's claims, so detection, the momentum counts and both briefs exclude
them the next time anything is counted.
"""
from __future__ import annotations

import dataclasses
import logging
import re
from dataclasses import dataclass, field
from typing import Literal

from django.db.models import Q
from pydantic import BaseModel, Field

from apps.evidence.models import (
    NOT_INDEPENDENT,
    ContentItem,
    Observation,
    SourceClass,
    promotion_reason,
)
from apps.operations.models import AuditEvent

from .llm.client import LLMClient, LLMInvalidOutput, LLMUnavailable, cached_system, gate_tier
from .llm.costs import CostCapExceeded
from .models import Claim

logger = logging.getLogger(__name__)

PROMPT_VERSION = "source-class-v3"

#: Accounts that belong to supplement brands, sellers and their own product
#: lines, matched in the account name with spaces and punctuation removed. The
#: model called @oxfordhealthspan independent because the post was educational;
#: a brand's own channel is brand-owned whatever it says (Mark, 2 Dec). Add to
#: this as brands are found; an operator can also decide any one source.
BRAND_ACCOUNTS = (
    "oxfordhealthspan", "donotage", "bigvita", "losoki", "timelinelongevity", "mitopure",
    "drberghealth", "drbergofficial", "nootropicsdepot", "jarrow", "naturesway", "thorne",
    "lifeextension", "nowfoods", "doctorsbest", "gardenoflife", "minaturals", "lovewellness",
    "kayanaturals", "organicgreenslab", "gunnerpharma", "wellbeingnutrition",
    "estalifeofficial", "pureintegrativepharmacy", "varrorbiotech", "momentous", "ag1",
    "athleticgreens", "seed", "pendulumlife", "novos", "renuebyscience", "prohealthlongevity",
    "elysium", "tru-niagen", "truniagen", "qualia", "neurohacker", "thrivemarket",
)


def _brand_account(creator: str) -> str:
    """The brand a creator's account name belongs to, or ""."""
    key = re.sub(r"[^a-z0-9]", "", (creator or "").lower())
    if not key:
        return ""
    for brand in BRAND_ACCOUNTS:
        b = re.sub(r"[^a-z0-9]", "", brand)
        # Short names must be the whole handle ("seed", "ag1"); longer ones may
        # sit inside it ("oxfordhealthspanofficial").
        if key == b or (len(b) >= 6 and b in key):
            return brand
    return ""
BATCH = 30
RULE, MODEL = "rule", "model"

SYSTEM = """\
You classify who is speaking in social posts, videos, podcasts and web pages \
about supplements and health, for a market-research brief. For each source, \
decide ONE class:

- brand_owned: the account or publisher is a company, brand, shop, retailer, \
clinic or practitioner that sells supplements or health products, speaking on \
its own channel. A handle that is a company or product name (for example \
oxfordhealthspan, a supplement company) is brand_owned even when the post is \
educational or critical of other products. A doctor or influencer known for \
selling their own supplement line is brand_owned.
- promotional: a person or outlet pushing a specific named product or brand: \
the brand name featured, a buy link, discount code, shop tag, "link in bio", \
giveaway, unboxing, or ad-like wording, with or without an #ad tag.
- independent: a person, publication or researcher discussing the topic with \
no sign of selling or pushing a particular product. Naming a brand while \
comparing several, or criticising one, can still be independent.
- uncertain: you cannot tell from what is given (e.g. a handle that may be a \
seller, or a caption too short to judge).

A missing #ad tag does NOT make a source independent. When the evidence points \
both ways, choose uncertain rather than independent. A Reddit post comes from \
an unnamed member of the community it names; the community name is not an \
account. Judge the post itself: a member describing their own experience or \
asking a question is independent unless it pushes a named product, a seller or \
a code. Give a reason of at most \
20 words naming what decided it (the brand, the code, the handle)."""


class Verdict(BaseModel):
    ref: str = Field(description="The source reference exactly as given, e.g. I123 or O45.")
    source_class: Literal["independent", "brand_owned", "promotional", "uncertain"]
    reason: str = Field(description="At most 20 words.")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


@dataclass
class Classified:
    items: int = 0
    observations: int = 0
    by_class: dict[str, int] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)

    def count(self, cls: str) -> None:
        self.by_class[cls] = self.by_class.get(cls, 0) + 1


def tier():
    # The gate model: a four-way label, not reasoning. Room for a batch.
    return dataclasses.replace(gate_tier(), max_output_tokens=4000)


def _poster(item: ContentItem) -> str:
    # A Reddit item's creator is the community it was posted in, not the
    # poster: r/MTHFR read as an "MTHFR account" and members' posts were
    # called uncertain (dry run, 4 Dec).
    creator = item.creator or ""
    if item.platform == "reddit" and not creator.startswith("u/"):
        return f"a member posting in the community r/{creator or 'unknown'}"
    return f"account: {item.creator or 'unknown'}"


def _item_line(item: ContentItem) -> str:
    caption = " ".join((item.description or "").split())[:500]
    return (f"I{item.pk} | {item.platform_label} | {_poster(item)} | "
            f"title: {item.title[:200]} | caption: {caption}")


def _observation_line(o: Observation) -> str:
    excerpt = " ".join((o.excerpt or "").split())[:500]
    return (f"O{o.pk} | {o.get_source_type_display()} | url: {o.url[:200]} | "
            f"title: {o.title[:200]} | excerpt: {excerpt}")


def _collected_item_id(observation: Observation) -> int | None:
    from .promotion import collected_item_id

    return collected_item_id(observation)


def _set(obj, cls: str, reason: str, by: str) -> None:
    obj.source_class = cls
    obj.source_class_reason = reason[:300]
    obj.source_class_by = by[:200]
    obj.save(update_fields=["source_class", "source_class_reason", "source_class_by"])


def _rules_for_items(items: list[ContentItem], result: Classified) -> list[ContentItem]:
    """Apply hand marks and the promotion pattern; return what is left for the model."""
    marks: dict[int, tuple[str, str]] = {}
    for o in Observation.objects.filter(Q(is_ad=True) | Q(is_brand_content=True)):
        item_id = _collected_item_id(o)
        if item_id is not None:
            marks.setdefault(item_id, (
                SourceClass.BRAND_OWNED if o.is_brand_content else SourceClass.PROMOTIONAL,
                f"marked {'brand content' if o.is_brand_content else 'advertising'} "
                f"by hand (O{o.pk})",
            ))
    left = []
    for item in items:
        if item.pk in marks:
            cls, reason = marks[item.pk]
        elif brand := _brand_account(item.creator):
            cls, reason = SourceClass.BRAND_OWNED, f"the account of a supplement brand ({brand})"
        else:
            reason = promotion_reason(item.title, item.description)
            cls = SourceClass.PROMOTIONAL if reason else ""
        if cls:
            _set(item, cls, reason, RULE)
            result.items += 1
            result.count(cls)
        else:
            left.append(item)
    return left


def _ask(lines: list[str], transport=None) -> dict[str, Verdict]:
    answer = LLMClient(transport=transport).structured(
        schema=Verdicts,
        tier=tier(),
        purpose="source_classification",
        prompt_version=PROMPT_VERSION,
        system=cached_system(SYSTEM),
        user=f"Classify these {len(lines)} sources:\n\n" + "\n".join(lines),
    )
    return {v.ref.strip().upper(): v for v in answer.verdicts}


def classify(*, items=None, observations=None, transport=None,
             actor_label: str = "system", limit: int | None = None) -> Classified:
    """Classify every unclassified source that can reach a brief.

    By default: items with claims, and observations that are not search
    figures, catalogue pages or research. Operator decisions are never redone.
    """
    result = Classified()
    if items is None:
        items = (ContentItem.objects.filter(source_class="", claims__isnull=False)
                 .distinct().select_related("source").order_by("-published_at"))
    items = list(items[:limit] if limit else items)
    if observations is None:
        observations = Observation.objects.filter(source_class="").exclude(
            source_type__in=("search_estimate", "google_trends", "catalogue", "research"))
    observations = list(observations)

    left = _rules_for_items(items, result)

    # Observations: hand marks first; collected ones take their item's class.
    item_class = dict(ContentItem.objects.filter(
        pk__in=[i for i in (_collected_item_id(o) for o in observations) if i]
    ).exclude(source_class="").values_list("pk", "source_class"))
    ask_obs = []
    for o in observations:
        if o.is_brand_content or o.is_ad:
            cls = SourceClass.BRAND_OWNED if o.is_brand_content else SourceClass.PROMOTIONAL
            _set(o, cls, "marked by hand", RULE)
        elif (reason := promotion_reason(o.title, o.excerpt)):
            _set(o, SourceClass.PROMOTIONAL, reason, RULE)
        elif _collected_item_id(o) in item_class:
            item_id = _collected_item_id(o)
            _set(o, item_class[item_id], f"as collected item {item_id}", RULE)
        elif _collected_item_id(o) is not None:
            continue  # follows its item once the item is decided
        elif brand := _brand_account((o.excerpt or "").split(":", 1)[0]):
            _set(o, SourceClass.BRAND_OWNED, f"the account of a supplement brand ({brand})", RULE)
        else:
            ask_obs.append(o)
            continue
        result.observations += 1
        result.count(o.source_class)

    pending = [(f"I{i.pk}", i, _item_line(i)) for i in left] + [
        (f"O{o.pk}", o, _observation_line(o)) for o in ask_obs
    ]
    for start in range(0, len(pending), BATCH):
        batch = pending[start:start + BATCH]
        try:
            verdicts = _ask([line for _, _, line in batch], transport=transport)
        except (LLMUnavailable, LLMInvalidOutput, CostCapExceeded) as exc:
            result.failures.append(f"{type(exc).__name__}: {exc}")
            logger.warning("Source classification batch failed: %s", exc)
            if isinstance(exc, (LLMUnavailable, CostCapExceeded)):
                break
            continue
        for ref, obj, _ in batch:
            verdict = verdicts.get(ref)
            if verdict is None:
                continue  # left unclassified: picked up on the next pass
            _set(obj, verdict.source_class, verdict.reason, MODEL)
            if isinstance(obj, ContentItem):
                result.items += 1
            else:
                result.observations += 1
            result.count(verdict.source_class)

    # A collected observation follows its item, now that items are decided.
    for o in Observation.objects.filter(source_class="", provenance__contains="item "):
        item_id = _collected_item_id(o)
        cls = item_class.get(item_id) or ContentItem.objects.filter(pk=item_id).values_list(
            "source_class", flat=True).first()
        if cls:
            _set(o, cls, f"as collected item {item_id}", RULE)

    if result.items or result.observations:
        AuditEvent.objects.create(
            kind=AuditEvent.Kind.SYSTEM,
            actor_realm=AuditEvent.Realm.SYSTEM,
            actor_label=actor_label,
            message=(f"Classified {result.items} item(s) and {result.observations} "
                     f"observation(s) by who is speaking: "
                     + ", ".join(f"{SourceClass(k).label.lower()} {v}"
                                 for k, v in sorted(result.by_class.items()))
                     + (f"; {len(result.failures)} batch(es) failed" if result.failures else "")
                     + "."),
            context={"by_class": result.by_class, "failures": result.failures[:5]},
        )
    return result


def decide(obj, cls: str, *, reason: str, actor_label: str) -> None:
    """An operator's decision on one item or observation. Final: no pass redoes it.

    Deciding INDEPENDENT returns the item's claims to the count; any other
    class takes them out.
    """
    cls = SourceClass(cls)
    if not reason.strip():
        raise ValueError("Say why: the reason is shown beside the source.")
    _set(obj, cls, reason.strip(), actor_label)
    if isinstance(obj, ContentItem):
        Claim.objects.filter(content_item=obj).update(is_sponsored=cls in NOT_INDEPENDENT)
    AuditEvent.objects.create(
        kind=AuditEvent.Kind.REVIEW,
        actor_realm=AuditEvent.Realm.OPERATOR,
        actor_label=actor_label,
        message=f"{obj} classified {cls.label.lower()} by hand: {reason.strip()}",
        context={"class": cls.value, "object": f"{type(obj).__name__}:{obj.pk}"},
    )
