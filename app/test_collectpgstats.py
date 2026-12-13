from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import MagicMock, patch

from django.utils import timezone

from app.management.commands.collectpgstats import collect_query_samples


class CollectPostgresQuerySamplesTests(TestCase):
    @patch('app.management.commands.collectpgstats.transaction.atomic', return_value=nullcontext())
    @patch('app.management.commands.collectpgstats.PostgresQuerySample.objects.bulk_create')
    @patch('app.management.commands.collectpgstats.PostgresQueryStatState.objects.bulk_create')
    @patch('app.management.commands.collectpgstats.PostgresQueryStatState.objects.filter')
    @patch('app.management.commands.collectpgstats.connection.cursor')
    def test_fetches_query_text_only_for_changed_statement_counters(
        self, cursor_factory, state_filter, state_bulk_create, sample_bulk_create, _atomic
    ):
        old_counters = {
            'calls': 10,
            'total_exec_time': 100.0,
            'rows': 5,
            'shared_blks_hit': 20,
            'shared_blks_read': 3,
            'temp_blks_read': 0,
            'temp_blks_written': 0,
            'wal_bytes': 100,
        }
        changed_row = (
            1, 2, 101, True, 'kinopub_db', 'kinopub_user',
            11, 110.0, 7, 22, 4, 0, 0, 150,
        )
        new_row = (
            1, 2, 102, True, 'kinopub_db', 'kinopub_user',
            0, 0.0, 0, 0, 0, 0, 0, 0,
        )
        counters_cursor = MagicMock()
        counters_cursor.__enter__.return_value = counters_cursor
        counters_cursor.fetchall.return_value = [changed_row, new_row]
        query_cursor = MagicMock()
        query_cursor.__enter__.return_value = query_cursor
        query_cursor.fetchall.return_value = [
            (1, 2, 101, True, 'SELECT changed statement'),
            (1, 2, 102, True, 'SELECT new statement'),
        ]
        cursor_factory.side_effect = [counters_cursor, query_cursor]
        state_filter.return_value.values_list.return_value = [
            (1, 2, 101, True, old_counters),
        ]

        self.assertEqual(collect_query_samples(timezone.now()), 1)

        self.assertEqual(cursor_factory.call_count, 2)
        self.assertNotIn('s.query,', counters_cursor.execute.call_args.args[0])
        self.assertEqual(
            state_filter.return_value.values_list.call_args.args,
            ('database_oid', 'user_oid', 'query_id', 'is_toplevel', 'counters'),
        )
        self.assertEqual(
            query_cursor.execute.call_args.args[1],
            [[1, 1], [2, 2], [101, 102], [True, True]],
        )

        states = state_bulk_create.call_args.args[0]
        self.assertEqual(len(states), 2)
        self.assertEqual(states[1].query, 'SELECT new statement')
        self.assertEqual(states[1].counters['calls'], 0)

        samples = sample_bulk_create.call_args.args[0]
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].query, 'SELECT changed statement')
        self.assertEqual(samples[0].calls, 1)
        self.assertEqual(samples[0].shared_blks_read, 1)
