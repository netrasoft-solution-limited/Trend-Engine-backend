"""A passage is evidence for a story only if it is about the story (Mark, 2 Dec)."""
from types import SimpleNamespace as NS

from apps.intelligence import excerpts


def story(title, statement=""):
    return NS(title=title, statement=statement)


def claim(quote, subject=""):
    return NS(quote=quote, text=quote, subject=subject)


def test_a_passage_about_another_ingredient_is_not_about_the_story():
    berberine = story("Berberine as nature's Ozempic", "Creators compare berberine with GLP-1s.")
    off = claim("Spermidine, found in wheat germ, extends lifespan.", subject="spermidine")

    assert not excerpts.is_about(off, berberine)


def test_a_passage_naming_the_subject_is():
    berberine = story("Berberine as nature's Ozempic")

    assert excerpts.is_about(claim("I take berberine before meals."), berberine)


def test_a_claim_whose_subject_the_story_is_about_counts_even_without_the_word():
    d3 = story("Vitamin D3 and K2 together", "People pair vitamin K2 with D3 for calcium.")

    assert excerpts.is_about(claim("Take them together with a fatty meal.", subject="vitamin K2"),
                             d3)
