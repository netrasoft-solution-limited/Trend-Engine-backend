"""Consumer stories: what people are trying to do, with ingredients as support.

Mark, 2 Dec: "The 57-page opportunity sample remains centred on four ingredient
dossiers ... The attached benchmark shows the broader consumer direction:
everyday fibre, strength after 40, energy beyond coffee, evening routines and
everyday calm. Discover and select defensible stories from fresh evidence; do
not force those particular topics or a breakout claim. Ingredients should
support the story. 'Keep on watch' is valid when the evidence warrants it."

What it does:

  1. Takes the subjects of the window's independent claims (the same set
     ingredient discovery reads), with how many items raised each.
  2. Asks the model once to group them into consumer conversations: a need,
     an audience, an occasion or a format, in words a shopper would use, with
     the ingredients and formats that support each and the exact Google
     queries a shopper would type.
  3. Counts items, creators and channels from the claims themselves, never
     from the model, and keeps the best supported.

Like ingredient discovery, the result is a list for an analyst: a story
becomes a candidate, and reaches a brief, only when someone adds it.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, Field

from apps.enrichment.llm.client import LLMClient, cached_system, extraction_tier
from apps.enrichment.models import ModelRun
from apps.operations.models import AuditEvent

from .discovery import subject_claims, window
from .models import Candidate, DiscoveredIngredient

logger = logging.getLogger(__name__)

PROMPT_VERSION = "stories/2026-12-05b"
#: Subjects shown to the model, most discussed first. One call.
MAX_SUBJECTS = 700
MIN_ITEMS = 3
MIN_CREATORS = 3
KEEP = 8
MAX_CLAIMS = 60

INSTRUCTIONS = """You find consumer stories for a supplement brand's commercial team.

You are given numbered subjects of claims people made in podcasts, videos and
posts during the last 30 days, each with how many separate items raised it.
Group them into the conversations consumers are having. A story is a need, an
audience, an occasion or a format, in plain words a shopper would recognise:
for example a routine people want to keep, a group of people looking after
something specific, or a format replacing another. It is not one ingredient's
mechanism, a disease treatment, or a list of studies.

For each story give:
- `title`: at most six words naming the need, audience, occasion or format in
  consumer language. Never start with or centre on an ingredient: write
  "Steadier blood sugar", not "Berberine for blood sugar"; "Staying strong
  after 40", not "Creatine for ageing".
- `conversation`: one or two sentences: who is talking, what they want, and
  what occasion or format is involved. Say only what the subjects show.
- `subjects`: the numbers of every subject that belongs to it. A subject may
  belong to one story only.
- `ingredients`: the ingredients, product types or formats named in those
  subjects that support the story, common names only.
- `search_queries`: two to four exact Google queries a US shopper with this
  need would type, short and lower case.

Rules:
- Use only the subjects given. Invent nothing; claim nothing about growth.
- Return between three and eight stories, the best supported first. Leave out
  anything only one or two subjects support.
- Leave out prescription drugs, medical procedures and stories about a single
  brand, and conversations only about foods or drinks that no supplement
  serves.
- Two stories about the same ingredient are one story unless the people and
  their need clearly differ."""


class Story(BaseModel):
    title: str
    conversation: str
    subjects: list[int] = Field(default_factory=list)
    ingredients: list[str] = Field(default_factory=list)
    search_queries: list[str] = Field(default_factory=list)


class Stories(BaseModel):
    stories: list[Story] = Field(default_factory=list)


def _known(organization) -> dict[str, Candidate]:
    return {c.name.lower(): c for c in Candidate.objects.filter(organization=organization)}


#: Words too general to stand for a story in the catalogue check: "protein"
#: matched 17 listings, probiotics among them (5 Dec).
GENERIC = {"protein", "vitamins", "minerals", "supplements", "multivitamin", "food", "diet"}


def discover(organization, *, client: LLMClient | None = None,
             actor_label: str = "system") -> list[DiscoveredIngredient]:
    """Propose consumer stories for this client from the current window."""
    start, end = window()
    subjects = dict(list(subject_claims(start, end).items())[:MAX_SUBJECTS])
    if not subjects:
        return []
    numbered = list(subjects)
    listing = "\n".join(
        f"{n}. {s} ({len({c.content_item_id for c in subjects[s]})} item(s))"
        for n, s in enumerate(numbered, start=1)
    )
    result = (client or LLMClient()).structured(
        schema=Stories,
        tier=extraction_tier(),
        purpose=ModelRun.Purpose.DISCOVERY,
        prompt_version=PROMPT_VERSION,
        system=cached_system(INSTRUCTIONS),
        user=f"Client: {organization.name}\n\nSubjects:\n{listing}",
    )

    known, used = _known(organization), set()
    proposals = []
    for story in result.stories:
        title = " ".join(story.title.split())
        ids = [i for i in story.subjects if 1 <= i <= len(numbered) and i not in used]
        if not title or not ids:
            continue
        used.update(ids)
        rows = [c for i in ids for c in subjects[numbered[i - 1]]]
        existing = known.get(title.lower())
        if existing is not None:
            # The same story found again: its new claims join its evidence,
            # and the cycle's refresh collects them (approval is withdrawn).
            if existing.is_story:
                fresh = [c.pk for c in rows if c.pk not in existing.claim_ids]
                if fresh:
                    existing.claim_ids = [*existing.claim_ids, *fresh][-MAX_CLAIMS * 3:]
                    existing.save(update_fields=["claim_ids", "updated_at"])
            continue
        items = {c.content_item_id for c in rows}
        creators = {
            (c.content_item.creator or c.content_item.source.name).strip().lower() for c in rows
        }
        if len(items) < MIN_ITEMS or len(creators) < MIN_CREATORS:
            continue
        channels = sorted({c.content_item.platform for c in rows})
        proposals.append((story, title, items, creators, channels, rows, ids))

    proposals.sort(key=lambda p: (-len(p[4]), -len(p[2]), p[1]))
    with transaction.atomic():
        return _save(organization, proposals, numbered, len(subjects), start, end,
                     timezone.now(), actor_label)


def _save(organization, proposals, numbered, subject_count, start, end, now, actor_label):
    DiscoveredIngredient.objects.filter(
        organization=organization, status=DiscoveredIngredient.Status.NEW,
        kind=Candidate.Kind.STORY,
    ).delete()
    found = []
    for story, title, items, creators, channels, rows, ids in proposals[:KEEP]:
        rows = sorted(rows, key=lambda c: (not c.is_cited, c.pk))
        found.append(DiscoveredIngredient.objects.create(
            organization=organization,
            kind=Candidate.Kind.STORY,
            name=title[:120],
            conversation=" ".join(story.conversation.split()),
            ingredients=list(dict.fromkeys(
                " ".join(i.split()) for i in story.ingredients
                if i.strip() and i.strip().lower() not in GENERIC))[:8],
            search_terms=list(dict.fromkeys(" ".join(q.lower().split())
                                            for q in story.search_queries if q.strip()))[:4],
            items=len(items),
            creators=len(creators),
            channels=channels,
            subjects=[numbered[i - 1] for i in ids],
            claim_ids=list(dict.fromkeys(c.pk for c in rows))[:MAX_CLAIMS],
            window_start=start,
            window_end=end,
            discovered_at=now,
        ))
    AuditEvent.objects.create(
        kind=AuditEvent.Kind.SYSTEM,
        actor_realm=AuditEvent.Realm.SYSTEM,
        actor_label=actor_label,
        organization=organization,
        message=(f"Story discovery read {subject_count} subject(s) and proposed "
                 f"{len(found)} consumer stor{'y' if len(found) == 1 else 'ies'}."),
        context={"proposed": [d.name for d in found]},
    )
    return found
