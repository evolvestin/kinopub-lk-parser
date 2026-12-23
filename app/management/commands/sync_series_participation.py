from django.core.management.base import BaseCommand, CommandError

from app.services.tmdb_series_participation import sync_tmdb_series_participation


class Command(BaseCommand):
    help = 'Import global TMDB episode counts for series with local participants.'

    def add_arguments(self, parser):
        parser.add_argument('--batch', type=int, default=200)
        parser.add_argument('--workers', type=int, default=16)
        parser.add_argument('--all', action='store_true')

    def handle(self, *args, **options):
        if options['batch'] < 1 or not 1 <= options['workers'] <= 16:
            raise CommandError('Invalid batch or worker count')
        stored = unavailable = 0
        while True:
            result = sync_tmdb_series_participation(options['batch'], options['workers'])
            if result.get('busy'):
                raise CommandError('Another import is running')
            stored += result['stored']
            unavailable += result['unavailable']
            self.stdout.write(f'stored={stored} unavailable={unavailable}')
            if result.get('errors'):
                raise CommandError(f"Temporary TMDB errors for {result['errors']} series; rerun to resume")
            if not options['all'] or not any(result.values()):
                break
