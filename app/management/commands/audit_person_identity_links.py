import json

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F

from app.models import Person


class Command(BaseCommand):
    help = "List linked people with conflicting TMDB IDs for identity review. Read-only."

    def add_arguments(self, parser):
        parser.add_argument("--after-id", type=int, default=0)
        parser.add_argument("--limit", type=int, default=0)

    def handle(self, *args, **options):
        if options["after_id"] < 0 or options["limit"] < 0:
            raise CommandError("after-id and limit must be nonnegative")
        links = (
            Person.objects.filter(
                id__gt=options["after_id"],
                tmdb_id__isnull=False,
                master_person__master_person__isnull=True,
                master_person__tmdb_id__isnull=False,
            )
            .exclude(tmdb_id=F("master_person__tmdb_id"))
            .select_related("master_person")
            .order_by("id")
        )
        if options["limit"]:
            links = links[:options["limit"]]
        for alias in links.iterator(chunk_size=500):
            master = alias.master_person
            self.stdout.write(json.dumps({
                "alias_id": alias.id,
                "alias_name": alias.name,
                "alias_tmdb_id": alias.tmdb_id,
                "master_id": master.id,
                "master_name": master.name,
                "master_tmdb_id": master.tmdb_id,
                "master_kinopoisk_id": master.kinopoisk_person_id,
            }, ensure_ascii=False))
