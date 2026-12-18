from django.conf import settings
from django.conf.urls.static import static
from django.urls import path, re_path
from django.views.generic.base import RedirectView

from app import views
from app import public_site
from app.health_api import public_fast_health
from app.backup_endpoint import backup_signal
from app.admin_site import admin_site
from app.views import vite_proxy_view

if settings.DEBUG:
    proxy_patterns = [
        # Убеждаемся, что захватываем всё, что начинается с __vite__
        re_path(r'^__vite__/(?P<path>.*)$', vite_proxy_view),
        path('__vite__/', vite_proxy_view, {'path': ''}),
    ]
else:
    proxy_patterns = []

urlpatterns = proxy_patterns + [
    path('robots.txt', views.robots_txt, name='robots_txt'),
    path('', public_site.home, name='index'),
    path('about/', public_site.about, name='public_about'),
    path('offer/', public_site.legal_page, {'document': 'offer'}, name='public_offer'),
    path('privacy/', public_site.legal_page, {'document': 'privacy'}, name='public_privacy'),
    path('catalog/', public_site.catalog, name='public_catalog'),
    path('preview/wishlist/', public_site.wishlist_demo, name='public_wishlist_demo'),
    path('catalog/<int:show_id>/', public_site.show_detail, name='public_show'),
    path('guide/', public_site.guide_index, name='public_guides'),
    path('guide/<slug:slug>/', public_site.guide_detail, name='public_guide'),
    path('sitemap.xml', public_site.sitemap, name='public_sitemap'),
    path('sitemap-shows-<int:page>.xml', public_site.sitemap_shows, name='public_sitemap_shows'),
    path('api/internal/articles/<slug:slug>/', public_site.article_api),
    path('api/internal/articles/assets/<slug:slug>/', public_site.article_asset_api),
    re_path(r'^articles/assets/(?P<slug>[a-z0-9-]+)/(?P<filename>[A-Za-z0-9_-][A-Za-z0-9._-]*\.(?:png|jpe?g|webp))$', public_site.article_asset),
    path('api/public/visit/', public_site.visit_event),
    path('health/', public_fast_health, name='public_fast_health'),
    path('backup', backup_signal, name='backup_signal'),
    path('metrics/', views.metrics, name='metrics'),
    path('admin/', admin_site.urls),
    path(
        'api/internal/kinopub-code/',
        views.internal_kinopub_code,
        name='internal_kinopub_code',
    ),
    path('api/image_proxy/', views.proxy_image_view, name='proxy_image_view'),
    path(
        'api/admin/wishlist/folder/<int:folder_id>/',
        views.admin_get_folder_content,
        name='admin_get_folder_content',
    ),
    path('api/admin/global_stats/', views.admin_get_global_stats, name='admin_get_global_stats'),
    path(
        'favicon.ico', RedirectView.as_view(url=settings.STATIC_URL + 'favicon.ico', permanent=True)
    ),
    path('api/metrics/details/<str:key>/', views.get_metric_details, name='get_metric_details'),
    path('api/metrics/queue_update/', views.queue_update_details, name='queue_update_details'),
    path('api/metrics/merge_persons/', views.merge_persons_api, name='merge_persons_api'),
    path(
        'api/metrics/reject_person_photo/',
        views.reject_person_photo_api,
        name='reject_person_photo_api',
    ),
    # WebApp Endpoints
    path('webapp/', views.webapp_index, name='webapp_index'),
    path('api/webapp/theme/', views.webapp_save_theme, name='webapp_save_theme'),
    path('api/webapp/analytics/', views.webapp_analytics, name='webapp_analytics'),
    path(
        'webapp-preview-app/<int:telegram_id>/',
        views.webapp_preview_app,
        name='webapp-preview-app',
    ),
    path('webapp-preview/<int:telegram_id>/', views.webapp_preview, name='webapp-preview'),
    path(
        'api/webapp/collection/<str:collection_type>/<str:item_id>/',
        views.webapp_get_collection,
        name='webapp_get_collection',
    ),
    path('api/webapp/search/', views.webapp_search, name='webapp_search'),
    path(
        'api/webapp/detailed_stats/',
        views.webapp_get_detailed_stats,
        name='webapp_get_detailed_stats',
    ),
    path(
        'api/webapp/detailed_stats_periods/',
        views.webapp_get_stats_periods,
        name='webapp_get_stats_periods',
    ),
    path('api/webapp/bake_stats/', views.webapp_bake_stats, name='webapp_bake_stats'),
    path(
        'api/webapp/shared_stats/<str:stat_id>/',
        views.webapp_get_shared_stats,
        name='webapp_get_shared_stats',
    ),
    path('api/webapp/rate/', views.webapp_rate_show, name='webapp_rate_show'),
    path('api/webapp/delete_rating/', views.webapp_delete_rating, name='webapp_delete_rating'),
    path('api/webapp/get_episodes/', views.webapp_get_episodes, name='webapp_get_episodes'),
    path('api/webapp/show/<int:show_id>/', views.webapp_get_show_full, name='webapp_get_show_full'),
    path(
        'api/webapp/show/<int:show_id>/ratings_paginated/',
        views.webapp_get_show_ratings_paginated,
        name='webapp_get_show_ratings_paginated',
    ),
    path('api/webapp/wishlist/', views.webapp_wishlist_data, name='webapp_wishlist_data'),
    path('api/webapp/casino/', views.webapp_casino, name='webapp_casino'),
    path('api/webapp/add_view/', views.webapp_add_view, name='webapp_add_view'),
    path('api/webapp/remove_view/', views.webapp_remove_view, name='webapp_remove_view'),
    path(
        'api/webapp/show/<int:show_id>/notification_status/',
        views.webapp_show_notification_status,
        name='webapp_show_notification_status',
    ),
    path(
        'api/webapp/toggle_mute_notification/',
        views.webapp_toggle_mute_notification,
        name='webapp_toggle_mute_notification',
    ),
    path('api/bot/check/<int:telegram_id>/', views.check_bot_user),
    path('api/bot/backup/latest/', views.bot_latest_backup),
    path('api/bot/config/', views.bot_runtime_config),
    path('api/bot/register/', views.register_bot_user),
    path('api/bot/set_role/', views.set_bot_user_role),
    path('api/bot/update_user/', views.update_bot_user),
    path('api/bot/search/', views.bot_search_shows),
    path('api/bot/widget/', views.bot_widget_query),
    path('api/bot/show/<int:show_id>/', views.bot_get_show_details),
    path('api/bot/show/<int:show_id>/episodes/', views.bot_get_show_episodes),
    path('api/bot/show/<int:show_id>/ratings/', views.bot_get_show_ratings_details),
    path('api/bot/imdb/<str:imdb_id>/', views.bot_get_by_imdb),
    path('api/bot/assign_view/', views.bot_assign_view),
    path('api/bot/unassign_view/', views.bot_unassign_view),
    path('api/bot/toggle_claim/', views.bot_toggle_claim),
    path('api/bot/assign_group_view/', views.bot_assign_group_view),
    path('api/bot/unassign_group_view/', views.bot_unassign_group_view),
    path('api/bot/get_user_groups/', views.bot_get_user_groups),
    path('api/bot/toggle_view_user/', views.bot_toggle_view_user),
    path('api/bot/toggle_check/', views.bot_toggle_view_check),
    path('api/bot/rate/', views.bot_rate_show),
    path('api/bot/log/', views.bot_log_message),
    path('api/bot/log_entry/', views.bot_create_log_entry),
    path('api/bot/set_privacy/', views.bot_set_privacy),
    path('api/webapp/set_privacy/', views.webapp_set_privacy, name='webapp_set_privacy'),
]

if not settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
