from django.db.models import Q
from django.test import TestCase

from app.models import MutedShowNotification, Show, ViewHistory, ViewUser, WishlistFolder, WishlistItem
from app.tasks import episode_recipients


class EpisodeRecipientsTests(TestCase):
    def test_duplicate_paths_inactive_items_and_split_mutes(self):
        show, other = [Show.objects.create(title=str(i)) for i in range(2)]
        users = [ViewUser.objects.create(telegram_id=i, is_bot_active=i != 5) for i in range(8)]
        folder = WishlistFolder.objects.create(user=users[1])
        WishlistItem.objects.create(folder=folder, user=users[0], show=show)
        WishlistItem.objects.create(user=users[3], show=show, is_active=False)
        WishlistItem.objects.create(user=users[3], show=other)
        for n in range(2):
            ViewHistory.objects.create(show=show, episode_number=n).users.add(users[0], users[2], *users[4:7])
        MutedShowNotification.objects.create(user=users[4], show=show)
        MutedShowNotification.objects.create(user=users[6], show=show, is_active=False)
        MutedShowNotification.objects.create(user=users[6], show=other)
        original = ViewUser.objects.filter(
            Q(wishlist_items__show=show, wishlist_items__is_active=True)
            | Q(wishlist_folders__items__show=show, wishlist_folders__items__is_active=True)
            | Q(history__show=show),
            is_bot_active=True,
        ).exclude(muted_notifications__show=show, muted_notifications__is_active=True).distinct()
        expected = list(original)
        self.assertCountEqual(expected, users[:3])
        with self.assertNumQueries(1):
            self.assertEqual(list(episode_recipients(show)), expected)
