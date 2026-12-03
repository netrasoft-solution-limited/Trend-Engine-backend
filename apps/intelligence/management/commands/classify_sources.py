"""Classify sources by who is speaking, then recount (Mark, 2 Dec). Safe to rerun:
only unclassified sources are read, and an operator's decision is never redone."""
from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.enrichment import promotion, source_class
from apps.evidence.models import ContentItem, Observation


class Command(BaseCommand):
    help = "Classify sources brand-owned, promotional, independent or uncertain."

    def add_arguments(self, parser):
        parser.add_argument("--count", action="store_true",
                            help="Only say how many sources wait to be classified.")
        parser.add_argument("--limit", type=int, default=None, help="At most this many items.")

    def handle(self, *args, count=False, limit=None, **options):
        items = (ContentItem.objects.filter(source_class="", claims__isnull=False)
                 .distinct().count())
        observations = Observation.objects.filter(source_class="").exclude(
            Q(source_type__in=("search_estimate", "google_trends", "catalogue", "research"))
        ).count()
        self.stdout.write(f"Waiting: {items} item(s), {observations} observation(s).")
        if count:
            return
        result = source_class.classify(actor_label="classify_sources", limit=limit)
        moved = promotion.reclassify(actor_label="classify_sources").claims
        self.stdout.write(
            f"Classified {result.items} item(s), {result.observations} observation(s): "
            f"{result.by_class}. {moved} claim(s) moved out of the count."
            + (f" Failures: {result.failures[:3]}" if result.failures else "")
        )
        if moved:
            from django.utils import timezone

            from apps.intelligence import detection

            self.stdout.write(f"Rescored {detection.rescore_open(now=timezone.now())} signal(s).")
