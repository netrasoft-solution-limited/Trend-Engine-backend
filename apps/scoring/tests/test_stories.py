"""Consumer stories, with ingredients as support (Mark, 2 Dec)."""
from __future__ import annotations

import pytest

from apps.enrichment.llm.client import LLMClient
from apps.enrichment.tests.fakes import FakeTransport, respond
from apps.evidence.models import Observation
from apps.scoring import discovery, opportunities, stories
from apps.scoring.models import Candidate, DiscoveredIngredient
from apps.scoring.tests import test_signal_rank as shared
from apps.scoring.tests.test_discovery import said
from apps.sources.models import Source
from apps.tenancy.context import scoped

pytestmark = pytest.mark.django_db

evidence = shared.evidence
jarrow = shared.jarrow


def _numbers(*names):
    subjects = list(discovery.subject_claims(*discovery.window()))
    return [subjects.index(n.lower()) + 1 for n in names]


def test_stories_are_counted_from_the_claims_and_thin_ones_are_left_out(jarrow):
    for n, creator in enumerate(["Dr A", "Coach B"]):
        said("creatine for women over 40", creator, n=n, route=Source.Route.PODCAST)
    said("staying strong in midlife", "Dr C", n=5)
    said("caffeine alternatives", "Dr D", n=9)
    transport = FakeTransport([respond(stories.Stories(stories=[
        stories.Story(title="Strength after 40",
                      conversation="Midlife women ask how to stay strong.",
                      subjects=_numbers("creatine for women over 40", "staying strong in midlife"),
                      ingredients=["Creatine", "Creatine"],
                      search_queries=["Creatine for women", "creatine gummies"]),
        stories.Story(title="Energy beyond coffee", conversation="One mention.",
                      subjects=_numbers("caffeine alternatives"), ingredients=["Paraxanthine"],
                      search_queries=["caffeine alternatives"]),
    ]))])

    with scoped(jarrow):
        found = stories.discover(jarrow, client=LLMClient(transport=transport))

    assert [d.name for d in found] == ["Strength after 40"]
    story = found[0]
    assert story.kind == Candidate.Kind.STORY
    assert (story.items, story.creators, story.channels) == (3, 3, ["podcast", "youtube"])
    assert story.ingredients == ["Creatine"]
    assert story.search_terms == ["creatine for women", "creatine gummies"]
    assert len(story.claim_ids) == 3


def test_a_story_becomes_a_candidate_whose_evidence_is_its_own_claims(jarrow):
    claim = said("staying strong in midlife", "Dr C", n=7)
    with scoped(jarrow):
        found = DiscoveredIngredient.objects.create(
            organization=jarrow, kind=Candidate.Kind.STORY, name="Strength after 40",
            conversation="Midlife women ask how to stay strong.", ingredients=["Creatine"],
            search_terms=["creatine for women"], claim_ids=[claim.pk], items=3, creators=3,
            channels=["youtube"], subjects=["staying strong in midlife"],
            window_start=discovery.window()[0], window_end=discovery.window()[1],
            discovered_at=claim.content_item.published_at,
        )
        candidate = discovery.add_as_candidate(found, actor_label="abu")
        attached = list(candidate.observations.all())

    assert candidate.is_story and candidate.names == ["Creatine"]
    assert candidate.search_terms == ["creatine for women"]
    # The quote names no ingredient, but the story was discovered from it.
    assert len(attached) == 1 and not opportunities.excerpt_off_topic(attached[0], candidate)
    assert "Not found in the titles, terms or notes" in opportunities.gap_sentence(candidate)
    assert "Creatine" in opportunities.gap_sentence(candidate)


def test_ingredient_and_story_proposals_are_replaced_separately(jarrow):
    with scoped(jarrow):
        for kind in (Candidate.Kind.STORY, Candidate.Kind.INGREDIENT):
            DiscoveredIngredient.objects.create(
                organization=jarrow, kind=kind, name=f"old {kind}", items=3, creators=3,
                window_start=discovery.window()[0], window_end=discovery.window()[1],
                discovered_at="2026-12-01T00:00:00Z",
            )
        stories._save(jarrow, [], [], 0, *discovery.window(), "2026-12-02T00:00:00Z", "t")

        left = set(DiscoveredIngredient.objects.values_list("name", flat=True))
    assert left == {"old ingredient"}
    assert Observation.objects.count() == 0


def test_a_story_does_not_collect_every_post_that_names_its_ingredient(jarrow):
    own = said("creatine for staying strong after 50", "Dr C", n=31)
    said("creatine and kidney function", "Dr K", n=32)
    with scoped(jarrow):
        candidate = opportunities.create(
            jarrow, name="Staying strong as we get older", kind=Candidate.Kind.STORY,
            aliases=["creatine"], claim_ids=[own.pk], actor_label="abu")
        opportunities.collect(candidate, actor_label="abu")

        attached = list(candidate.observations.values_list("provenance", flat=True))
    assert len(attached) == 1 and attached[0].endswith(f"claim C{own.pk}")


def test_a_story_found_again_gains_the_new_claims(jarrow):
    first = said("staying strong in midlife", "Dr C", n=41)
    with scoped(jarrow):
        candidate = opportunities.create(
            jarrow, name="Strength after 40", kind=Candidate.Kind.STORY,
            aliases=["Creatine", "protein"], claim_ids=[first.pk], actor_label="abu")
    for n, creator in enumerate(["Dr A", "Coach B", "Dr D"]):
        said("strength training after 40", creator, n=50 + n)
    transport = FakeTransport([respond(stories.Stories(stories=[stories.Story(
        title="Strength after 40", conversation="Same story.",
        subjects=_numbers("strength training after 40"), ingredients=["Creatine", "protein"],
        search_queries=["creatine for women"])]))])

    with scoped(jarrow):
        found = stories.discover(jarrow, client=LLMClient(transport=transport))
        candidate.refresh_from_db()

    assert found == []
    assert len(candidate.claim_ids) == 4 and candidate.claim_ids[0] == first.pk
