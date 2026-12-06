"""New-product opportunities — Mark's second Jarrow workflow (20 Oct).

An analyst names a candidate the client may not sell; this module answers the
questions his New Product Opportunity Brief answers for each one:

  · IS IT A GAP? `check_gap` searches every name and alias across the live
    profile's listing names, terms and notes. A public catalogue cannot see
    retail-only lines or the pipeline, so the result stays "not found in N
    listings" until the client confirms it (`internal_check`).
  · WHERE WOULD IT SIT? `suggest_adjacent` proposes listings that share the
    candidate's theme; the analyst keeps or edits them.
  · WHAT IS THE EVIDENCE? Observations, attached by hand, each traceable.
  · WHAT SHOULD THE CLIENT DO? A commercial opening, a test, a next step and
    the gate it must pass. Drafted by one grounded model call or written by the
    analyst, and approved before any brief can use it.

The ranking is commercial judgement and is set by hand (`priority`). Nothing
here computes a market size or calls a candidate a winner.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta

from django.db import transaction
from django.db.models.functions import Coalesce
from django.utils import timezone
from pydantic import BaseModel, Field

from apps.clients import services as client_services
from apps.clients.models import ClientAsset
from apps.enrichment.llm.client import (
    LLMClient,
    LLMInvalidOutput,
    LLMUnavailable,
    cached_system,
    recommendation_tier,
)
from apps.enrichment.llm.costs import CostCapExceeded
from apps.enrichment.models import Claim, ModelRun
from apps.evidence.models import Observation, media_key, promotion_reason
from apps.operations.models import AuditEvent

from .models import Candidate

logger = logging.getLogger(__name__)

PROMPT_VERSION = "opportunity/2026-12-05"

#: Fields an analyst edits on the candidate page.
EDITABLE = ("opening", "why_it_matters", "test_plan", "next_step", "gate", "limits",
            "internal_note", "theme")


class OpportunityError(RuntimeError):
    """The candidate cannot be created, drafted or approved as asked."""


def split_names(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"[,;\n]", text or "") if p.strip()]


@transaction.atomic
def create(organization, *, name: str, aliases: str | list = "", theme: str = "",
           actor_label: str, kind: str = Candidate.Kind.INGREDIENT, conversation: str = "",
           search_terms: list | None = None, claim_ids: list | None = None) -> Candidate:
    name = name.strip()
    if not name:
        raise OpportunityError("Give the candidate a name.")
    if Candidate.objects.filter(organization=organization, name__iexact=name).exists():
        raise OpportunityError(f"{name} is already a candidate.")
    last = Candidate.objects.filter(organization=organization).order_by("-priority").first()
    candidate = Candidate.objects.create(
        organization=organization, name=name,
        aliases=split_names(aliases) if isinstance(aliases, str) else
        [a.strip() for a in aliases if a.strip()],
        theme=theme.strip(), priority=(last.priority + 1) if last else 1,
        created_by_label=actor_label, kind=kind, conversation=conversation.strip(),
        search_terms=list(search_terms or []), claim_ids=list(claim_ids or []),
    )
    _audit(organization, actor_label, f"Created candidate {name}", {"candidate_id": candidate.pk})
    check_gap(candidate, actor_label=actor_label)
    candidate.adjacent = suggest_adjacent(candidate)
    candidate.save(update_fields=["adjacent"])
    return candidate


def _pattern(term: str) -> re.Pattern:
    return re.compile(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])")


def names_candidate(text: str, candidate: Candidate) -> bool:
    """Whether these words name the candidate or one of its aliases."""
    lowered = (text or "").lower()
    return any(_pattern(n).search(lowered) for n in candidate.names if n.strip())


def _story_claim(observation, candidate: Candidate) -> bool:
    """A passage the story was discovered from is about it, named or not."""
    found = re.search(r"claim C(\d+)", observation.provenance or "")
    return bool(candidate.is_story and found and int(found.group(1)) in candidate.claim_ids)


def excerpt_off_topic(observation, candidate: Candidate) -> bool:
    """A collected excerpt that does not name the candidate is not evidence
    about it. A spermidine sentence was counted for berberine because the post
    mentioned both (Mark, 2 Dec): the quoted passage decides, not the post."""
    if not (observation.provenance or "").startswith("Collected automatically"):
        return False  # an analyst's entry says what it is about
    if _story_claim(observation, candidate):
        return False
    return not names_candidate(observation.excerpt, candidate)


def check_gap(candidate: Candidate, *, actor_label: str = "") -> dict:
    """Every listing in the live profile that names the candidate, and where."""
    profile = client_services.current_for(candidate.organization)
    if profile is None:
        raise OpportunityError(
            f"{candidate.organization.name} has no live profile, so there is no catalogue "
            f"to check {candidate.name} against."
        )
    listings = list(profile.assets.exclude(kind=ClientAsset.Kind.CATEGORY))
    patterns = [(n, _pattern(n)) for n in candidate.names]
    found = []
    for asset in listings:
        fields = {"name": asset.name, "terms": " ".join(asset.terms), "notes": asset.notes}
        for field, value in fields.items():
            hit = next((n for n, p in patterns if p.search(value.lower())), None)
            if hit:
                found.append({"name": asset.name, "family": asset.family,
                              "field": field, "term": hit})
                break
    result = {
        "checked_at": timezone.now().isoformat(),
        "profile": profile.citation,
        "listings": len(listings),
        "found": found,
    }
    candidate.gap_check = result
    candidate.save(update_fields=["gap_check", "updated_at"])
    _audit(candidate.organization, actor_label, f"Gap check on {candidate.name}",
           {"candidate_id": candidate.pk, "found": len(found), "listings": len(listings)})
    return result


def gap_sentence(candidate: Candidate) -> str:
    gap = candidate.gap_check or {}
    if not gap:
        return "Not yet checked against the catalogue."
    if candidate.is_story:
        return _story_gap_sentence(candidate, gap)
    if gap["found"]:
        names = ", ".join(sorted({f["name"] for f in gap["found"]}))
        return f"Found in {len(gap['found'])} of {gap['listings']} listings: {names}."
    return f"Not found in the titles, terms or notes of {gap['listings']} listings."


def _story_gap_sentence(candidate: Candidate, gap: dict) -> str:
    """Which of a story's ingredients the range already names, and which it
    does not: the story may be an existing-product one, a gap, or a format."""
    by_term: dict[str, list[str]] = {}
    for f in gap["found"]:
        by_term.setdefault(f["term"].lower(), []).append(f["name"])
    sold, missing = [], []
    for name in candidate.names:
        listings = by_term.get(name.lower())
        if listings:
            shown = ", ".join(sorted(set(listings))[:3])
            more = len(set(listings)) - 3
            sold.append(f"{name} ({shown}{f' and {more} more' if more > 0 else ''})")
        else:
            missing.append(name)
    parts = []
    if sold:
        parts.append("Already named in the range: " + "; ".join(sold) + ".")
    if missing:
        parts.append(f"Not found in the titles, terms or notes of {gap['listings']} listings: "
                     + ", ".join(missing) + ".")
    return " ".join(parts) or "No supporting ingredient to check."


def suggest_adjacent(candidate: Candidate, limit: int = 4) -> list[str]:
    """Listings that share a theme word (4+ letters) in their family, name or terms."""
    profile = client_services.current_for(candidate.organization)
    words = {w for w in re.findall(r"[a-z]{4,}", candidate.theme.lower())}
    if profile is None or not words:
        return []
    scored = []
    for asset in profile.assets.exclude(kind=ClientAsset.Kind.CATEGORY):
        haystack = " ".join([asset.family, asset.name, *asset.terms]).lower()
        score = sum(1 for w in words if w in haystack)
        if score:
            scored.append((-score, asset.name))
    return [name for _, name in sorted(scored)[:limit]]


def set_adjacent(candidate: Candidate, text: str, *, actor_label: str) -> list[str]:
    """Keep only names that are listings in the live profile; return the rest.

    Listing names contain commas ("NMN NAD+ Precursor, 300 mg"), so known names
    are found in the text first, longest first, and only what is left over is
    split on separators.
    """
    profile = client_services.current_for(candidate.organization)
    known = sorted(
        (a.name for a in profile.assets.all()) if profile else [], key=len, reverse=True
    )
    rest, found = text or "", []
    for name in known:
        at = rest.lower().find(name.lower())
        if at >= 0:
            found.append((at, name))
            rest = rest[:at] + " ; " + rest[at + len(name):]
    candidate.adjacent = [name for _, name in sorted(found)]
    _unapprove(candidate)
    candidate.save(update_fields=["adjacent", "approved_at", "approved_by_label", "updated_at"])
    _audit(candidate.organization, actor_label, f"Set adjacent listings on {candidate.name}",
           {"candidate_id": candidate.pk, "adjacent": candidate.adjacent})
    return [n for n in split_names(rest) if n.strip(" ;,")]


SEARCH_SOURCE_TYPES = ("search_estimate", "google_trends")


def attach(candidate: Candidate, ids: list[int], *, actor_label: str) -> tuple[list, list]:
    """Attach observations; one already attached for the same video is skipped.

    O62 and O65 were one Urolithin A video, attached by hand and then again by
    collection, and counted as two (Mark, 31 Oct). Skipped ids are returned
    with the missing ones, so the screen says they were not attached.
    """
    def video_key(o):
        # A search reading is not a video: every Trends reading of one export
        # shares one explore link, and keying on it silently skipped the
        # 15 Nov Spermidine and Ergothioneine readings.
        return "" if o.source_type in SEARCH_SOURCE_TYPES else o.media_key

    held = {video_key(o) for o in candidate.observations.all() if video_key(o)}
    found = []
    for o in Observation.objects.filter(pk__in=ids).order_by("pk"):
        key = video_key(o)
        if key and key in held:
            continue
        if key:
            held.add(key)
        found.append(o)
    candidate.observations.add(*found)
    attached = [o.pk for o in found]
    # A refreshed search reading updates figures the case already shows with
    # their dates; it is not new argument, so approval stands. Anything else
    # attached withdraws it, as any change to the evidence does.
    substantive = [o for o in found if o.source_type not in SEARCH_SOURCE_TYPES]
    if substantive and _unapprove(candidate):
        candidate.save(update_fields=["approved_at", "approved_by_label", "updated_at"])
    if attached:
        _audit(candidate.organization, actor_label,
               f"Attached {len(attached)} observation(s) to {candidate.name}",
               {"candidate_id": candidate.pk, "observation_ids": attached})
    return attached, [i for i in ids if i not in attached]


#: How far back collected episodes are searched — the briefs' research window.
COLLECT_DAYS = 30
COLLECTED_BY = "collected automatically"
COLLECTED_TYPES = {
    "youtube": Observation.SourceType.YOUTUBE,
    "podcast": Observation.SourceType.PODCAST,
    "tiktok": Observation.SourceType.TIKTOK,
    "instagram": Observation.SourceType.INSTAGRAM,
    "reddit": Observation.SourceType.REDDIT,
}


def collect(candidate: Candidate, *, actor_label: str) -> list[int]:
    """Attach every analysed podcast or video in the window that discusses it.

    Adding Urolithin A meant copying what collection had found into
    observations by hand (Mark, 30 Oct). Here each collected item whose claims
    name the candidate (or an alias) becomes one observation — its link, its
    publication date, the claim it made and where it came from — and is
    attached. Sponsored segments and duplicate uploads are left out, and the
    same item is never turned into a second observation. Attaching withdraws
    approval, like any change to the evidence, so new findings are read before
    the brief uses them. Returns the ids attached.
    """
    from datetime import timedelta

    # A story's evidence is the claims it was discovered from (Mark, 2 Dec:
    # consumer stories, with ingredients as support). Matching its ingredient
    # names pulled in every post that said "protein" or "magnesium", whatever
    # it was about (5 Dec drafts).
    own = set(candidate.claim_ids or []) if candidate.is_story else set()
    patterns = [] if candidate.is_story else [_pattern(n) for n in candidate.names if n.strip()]
    since = timezone.now() - timedelta(days=COLLECT_DAYS)
    # By publication date: an item found this week can be months old, and
    # collecting on discovery date let pre-window posts in (Mark, 15 Nov).
    claims = (
        Claim.objects.filter(is_sponsored=False)
        .annotate(said=Coalesce("content_item__published_at", "content_item__discovered_at"))
        .filter(said__gte=since)
        .exclude(content_item__duplicate_status="confirmed")
        .select_related("content_item__source")
        .order_by("-is_cited", "pk")
    )
    best: dict[int, Claim] = {}
    for claim in claims:
        # The quoted words must name the candidate: they are what the brief
        # shows (Mark, 2 Dec: a spermidine quote counted for berberine).
        quoted = (claim.shown_quote or claim.quote or "").lower()
        if claim.content_item_id not in best and (
                claim.pk in own or any(p.search(quoted) for p in patterns)):
            best[claim.content_item_id] = claim

    today = timezone.localdate()
    window_start = today - timedelta(days=COLLECT_DAYS)
    ids = []
    for claim in best.values():
        item = claim.content_item
        marker = f"Collected automatically: item {item.pk}"
        # One observation per item AND subject: a post about two ingredients
        # gives each the passage about it, not the first one quoted.
        existing = next(
            (o for o in Observation.objects.filter(provenance__startswith=f"{marker};")
             if names_candidate(o.excerpt, candidate)
             or o.provenance.endswith(f"claim C{claim.pk}")),
            None,
        )
        if existing is None:
            key = media_key(item.clean_url)
            attached = [o for o in candidate.observations.all() if key and o.media_key == key]
            if attached:
                # Already held for this video, entered another way: not twice.
                continue
            published = item.published_at.date() if item.published_at else None
            promoted = promotion_reason(item.title, item.description)
            existing = Observation.objects.create(
                url=item.clean_url,
                title=item.title[:500],
                source_type=COLLECTED_TYPES.get(item.platform, Observation.SourceType.OTHER),
                published_at=published,
                observed_at=today,
                topic=candidate.name,
                excerpt=f"{item.creator or item.source.name}: “{claim.shown_quote.strip()[:280]}”",
                is_old_material=bool(published and published < window_start),
                # Affiliate and paid posts are evidence of marketing, not of
                # independent interest, and the brief counts them apart.
                is_ad=bool(promoted),
                limitations=(
                    "Collected automatically; " + _said(item)
                    + ", not checked against any study it mentions."
                    + (f" The creator {promoted}." if promoted else "")
                ),
                event_key=_event_key(item),
                entered_by=COLLECTED_BY,
                provenance=f"{marker}; claim C{claim.pk}",
            )
        ids.append(existing.pk)
    new = [i for i in ids if not candidate.observations.filter(pk=i).exists()]
    if new:
        attach(candidate, new, actor_label=actor_label)
    return new


def _event_key(item) -> str:
    """One creator's repeated posts are one voice, not several independent events.

    Four Timeline gummy posts from one TikTok account counted as four
    independent events, beside the brief saying they were brand-linked.
    """
    handle = (item.creator or "").strip().lower()
    if item.platform in ("tiktok", "instagram") and handle.startswith("@"):
        return f"creator-{item.platform}:{handle}"
    return f"item-{item.duplicate_of_id or item.pk}"


def _said(item) -> str:
    method = getattr(getattr(item, "transcript", None), "method", "")
    if method == "caption_comments":
        return "quoted from the caption or a viewer comment (speech not transcribed)"
    if method == "post_text":
        return "quoted from the post"
    return "a speaker's statement quoted from the transcript"


def detach(candidate: Candidate, observation_id: int, *, actor_label: str) -> None:
    candidate.observations.remove(observation_id)
    if _unapprove(candidate):
        candidate.save(update_fields=["approved_at", "approved_by_label", "updated_at"])
    _audit(candidate.organization, actor_label, f"Detached O{observation_id} from {candidate.name}",
           {"candidate_id": candidate.pk, "observation_id": observation_id})


def _unapprove(candidate: Candidate) -> bool:
    """Anything the brief would print changed: the approval no longer covers it."""
    was = candidate.is_approved
    candidate.approved_at, candidate.approved_by_label = None, ""
    return was


def edit(candidate: Candidate, raw: dict, *, actor_label: str) -> Candidate:
    """An edit to an approved candidate withdraws the approval."""
    for key in EDITABLE:
        if key in raw:
            setattr(candidate, key, str(raw[key] or "").strip())
    if raw.get("status") in Candidate.Status.values:
        candidate.status = raw["status"]
    if raw.get("test_type", None) in Candidate.TestType.values:
        candidate.test_type = raw["test_type"]
    if raw.get("internal_check") in Candidate.InternalCheck.values:
        candidate.internal_check = raw["internal_check"]
    if str(raw.get("priority") or "").isdigit():
        candidate.priority = int(raw["priority"])
    was_approved = candidate.is_approved
    candidate.approved_at, candidate.approved_by_label = None, ""
    candidate.save()
    _audit(candidate.organization, actor_label, f"Edited candidate {candidate.name}",
           {"candidate_id": candidate.pk, "approval_withdrawn": was_approved})
    return candidate


def approve(candidate: Candidate, *, actor_label: str) -> Candidate:
    missing = [label for label, value in (
        ("the commercial opening", candidate.opening),
        ("the next step", candidate.next_step),
        ("the gate", candidate.gate),
    ) if not value.strip()]
    if not candidate.gap_check:
        missing.append("a catalogue gap check")
    if candidate.status != Candidate.Status.REJECTED and not candidate.observations.exists():
        missing.append("at least one observation")
    if missing:
        raise OpportunityError(f"{candidate.name} needs {', '.join(missing)} before approval.")
    candidate.approved_at, candidate.approved_by_label = timezone.now(), actor_label
    candidate.save(update_fields=["approved_at", "approved_by_label", "updated_at"])
    _audit(candidate.organization, actor_label, f"Approved candidate {candidate.name}",
           {"candidate_id": candidate.pk, "status": candidate.status}, kind=AuditEvent.Kind.REVIEW)
    return candidate


# ── Drafting the case ────────────────────────────────────────────────────────


class ProposedOpportunity(BaseModel):
    opening: str = Field(description="One sentence: the commercial opening for this client.")
    why_it_matters: str = Field(
        description="Two to four sentences on why the evidence could matter commercially, "
        "citing observations as O-numbers. Never claim efficacy."
    )
    test_type: str = Field(description="One of: customer, supplier, price, monitor.")
    test_plan: str = Field(description="What to test next, concretely, in two to four sentences.")
    next_step: str = Field(description="The next step in under fifteen words.")
    gate: str = Field(description="What must be true before advancing, in one or two sentences.")
    limits: str = Field(description="What this evidence does not show.")


INSTRUCTIONS = """\
You are a commercial analyst at Pure Play Ecommerce Consulting assessing whether
a supplement brand should test a new ingredient, or act on a consumer story. You
are given the candidate,
the catalogue gap check, the listings it would sit beside, and numbered
observations (O-numbers), each with its date, kind of figure and labels.

Rules:
- Use only the observations given. Cite them as O-numbers. Invent nothing.
- Keep figure kinds apart: a search estimate is a rolling monthly average; TikTok
  Shop counts are global lifetime totals; engagement is cumulative. Never add
  figures of different kinds, and never call a lifetime count growth.
- An advertisement or brand content shows response to marketing, not independent
  demand. Say so where it matters.
- A gap in the public catalogue is not a confirmed gap until the client checks
  retail-only lines and its pipeline.
- This is commercial research, not a launch recommendation. Make no health claims.
- Prefer a monitor recommendation when the evidence is old, single-channel or
  mostly paid.
- Each observation is marked CURRENT, OLDER, UNDATED, PROMOTIONAL or SEARCH.
  Only CURRENT observations are evidence of interest in the research window.
  OLDER and UNDATED ones are background: never describe them as recent. A
  search figure marked "not fresh" must be given with the date it was
  retrieved and never presented as current research.
- A consumer story is a need, audience, occasion or format. Lead with what
  people are trying to do; the ingredients support the story. The opening may
  be an existing product, a clearer format or use occasion, a gap, or a return
  to a category; say which the catalogue line supports. "Keep on watch"
  (test type monitor) is a valid answer when the evidence is thin.
"""


def _render(candidate: Candidate, observations: list[Observation]) -> str:
    if candidate.is_story:
        head = [
            f"Consumer story: {candidate.name}. {candidate.conversation}",
            f"Supporting ingredients and formats: {', '.join(candidate.aliases) or 'none named'}",
            f"Shopper search queries: {', '.join(candidate.search_terms) or 'none yet'}",
        ]
    else:
        head = [f"Candidate: {candidate.name}"
                + (f" (also sold as {', '.join(candidate.aliases)})" if candidate.aliases
                   else "")]
    lines = [
        f"Client: {candidate.organization.name}",
        *head,
        f"Catalogue: {gap_sentence(candidate)}",
        f"Would sit beside: {', '.join(candidate.adjacent) or 'not chosen'}",
        f"Research window: {timezone.localdate() - timedelta(days=COLLECT_DAYS)} to "
        f"{timezone.localdate()}",
        "",
        "Observations:",
    ]
    today = timezone.localdate()
    start = today - timedelta(days=COLLECT_DAYS)
    for o in observations:
        if o.source_type in SEARCH_SOURCE_TYPES:
            fresh = (o.metric_kind == Observation.MetricKind.TRENDS
                     and o.observed_at >= today - timedelta(days=14))
            standing = f"SEARCH ({'fresh' if fresh else 'not fresh'}, retrieved {o.observed_at})"
        elif o.is_ad or o.is_brand_content:
            standing = "PROMOTIONAL"
        elif o.is_old_material or (o.published_at and o.published_at < start):
            standing = f"OLDER (before {start})"
        elif not o.published_at and o.source_type not in ("catalogue", "research"):
            standing = "UNDATED"
        else:
            standing = "CURRENT"
        figure = (
            f" Figure: {o.metric_label or o.metric_value} ({o.get_metric_kind_display()})"
            if o.metric_kind else ""
        )
        search = (
            f" Query '{o.query}', {o.provider}, {o.geography}, {o.period}."
            if o.metric_kind in Observation.SEARCH_KINDS else ""
        )
        labels = f" Labels: {', '.join(o.labels)}." if o.labels else ""
        lines.append(
            f"O{o.pk} [{standing}]. {o.get_source_type_display()}, published "
            f"{o.published_at or 'unknown'}, observed {o.observed_at}: {o.title}. "
            f"{o.excerpt}{figure}{search}{labels} {o.limitations}".strip()
        )
    return "\n".join(lines)


def draft(candidate: Candidate, *, actor_label: str, client: LLMClient | None = None) -> Candidate:
    """Fill the case from the attached observations. The analyst then edits it."""
    observations = list(candidate.observations.order_by("published_at", "pk"))
    if not observations:
        raise OpportunityError(f"Attach observations to {candidate.name} before drafting.")
    if not candidate.gap_check:
        check_gap(candidate, actor_label=actor_label)
    llm = client or LLMClient()
    try:
        proposed = llm.structured(
            schema=ProposedOpportunity,
            tier=recommendation_tier(),
            purpose=ModelRun.Purpose.DRAFTING,
            prompt_version=PROMPT_VERSION,
            system=cached_system(INSTRUCTIONS),
            user=_render(candidate, observations),
        )
    except (CostCapExceeded, LLMUnavailable, LLMInvalidOutput) as exc:
        raise OpportunityError(f"Drafting failed: {exc}") from exc

    allowed = {o.pk for o in observations}
    content = {
        key: _drop_unknown(getattr(proposed, key), allowed)
        for key in ("opening", "why_it_matters", "test_plan", "next_step", "gate", "limits")
    }
    for key, value in content.items():
        setattr(candidate, key, value)
    test_type = proposed.test_type.strip().lower()
    candidate.test_type = test_type if test_type in Candidate.TestType.values else ""
    candidate.model_run = (
        ModelRun.objects.filter(purpose=ModelRun.Purpose.DRAFTING, prompt_version=PROMPT_VERSION)
        .order_by("-at").first()
    )
    candidate.approved_at, candidate.approved_by_label = None, ""
    candidate.save()
    _audit(candidate.organization, actor_label, f"Drafted the case for {candidate.name}",
           {"candidate_id": candidate.pk, "prompt_version": PROMPT_VERSION})
    return candidate


def _drop_unknown(text: str, allowed: set[int]) -> str:
    """Remove O-numbers the model was not given."""
    def keep(match):
        return match.group(0) if int(match.group(1)) in allowed else ""
    cleaned = re.sub(r"\bO(\d+)\b", keep, text.strip())
    cleaned = re.sub(r"\s*[,;]\s*(?=[,;)])", "", cleaned)
    cleaned = re.sub(r"(?<=\()\s*[,;]\s*", "", cleaned)
    cleaned = re.sub(r"\s*\(\s*\)", "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _audit(organization, actor_label: str, message: str, context: dict, *, kind: str = "") -> None:
    AuditEvent.objects.create(
        kind=kind or AuditEvent.Kind.CONFIG,
        actor_realm=AuditEvent.Realm.OPERATOR,
        actor_label=actor_label or "system",
        organization=organization,
        message=message,
        context=context,
    )
