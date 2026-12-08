from app.models import LogEntry


def get_latest_imdb_sync_at():
    """Return the newest successful IMDb ratings sync marker via its partial index."""
    return (
        LogEntry.objects.filter(
            module='syncimdbdata',
            level='INFO',
            message__startswith='IMDb sync complete:',
        )
        .order_by('-created_at')
        .values_list('created_at', flat=True)
        .first()
    )
