from django.urls import path

from core.snapshot import operational_snapshot_view

from .achievement_views import (
    achievement_current_view,
    achievement_prize_download_view,
    achievement_prize_image_view,
    achievement_shown_view,
)
from .dispatcher_pwa import dispatcher_manifest_view, dispatcher_service_worker_view
from .dispatcher_catalog import dispatcher_catalog_view
from .dispatcher_duty import background_presence_view
from .dispatcher_duty_offline import observations_view
from .views import (
    dispatcher_cancel_assignment_view,
    dispatcher_cancel_trip_view,
    dispatcher_trip_history_view,
    dispatcher_assign_truck_view,
    dispatcher_complete_trip_view,
    deputy_dispatcher_control_view,
    dispatcher_control_view,
    dispatcher_close_downtime_view,
    dispatcher_edit_trip_view,
    dispatcher_equipment_detail_view,
    dispatcher_manual_trip_view,
    dispatcher_move_excavator_view,
    dispatcher_service_close_shift_view,
    dispatcher_toggle_shift_view,
    driver_change_unload_point_view,
    driver_complete_trip_view,
    excavator_downtime_action_view,
    excavator_hourly_report_view,
    excavator_manifest_view,
    excavator_service_worker_view,
    excavator_shift_action_view,
    excavator_truck_loaded_cancel_view,
    excavator_work_settings_view,
    excavator_truck_loaded_view,
    excavator_work_view,
)

urlpatterns = [
    path('dispatcher.webmanifest', dispatcher_manifest_view, name='dispatcher_manifest'),
    path('dispatcher-sw.js', dispatcher_service_worker_view, name='dispatcher_service_worker'),
    path('excavator.webmanifest', excavator_manifest_view, name='excavator_manifest'),
    path('excavator-sw.js', excavator_service_worker_view, name='excavator_service_worker'),
    path('deputy-mining-manager/dispatcher/', deputy_dispatcher_control_view, name='deputy_dispatcher_control'),
    path(
        'deputy-mining-manager/dispatcher/card/<str:category>/<int:equipment_id>/',
        dispatcher_equipment_detail_view,
        {'deputy_viewer': True},
        name='deputy_dispatcher_equipment_detail',
    ),
    path('dispatcher/control/', dispatcher_control_view, name='dispatcher_control'),
    path('dispatcher/catalog/', dispatcher_catalog_view, name='dispatcher_catalog'),
    path('dispatcher/catalog/downtimes/<slug:audience>/', dispatcher_catalog_view, name='dispatcher_catalog_downtimes'),
    path(
        'dispatcher/catalog/downtimes/<slug:audience>/<int:reason_id>/',
        dispatcher_catalog_view,
        name='dispatcher_catalog_downtime_edit',
    ),
    path('dispatcher/catalog/<slug:section_key>/', dispatcher_catalog_view, name='dispatcher_catalog_section'),
    path('dispatcher/duty-presence/', background_presence_view, name='dispatcher_duty_presence'),
    path('dispatcher/duty-observations/', observations_view, name='dispatcher_duty_observations'),
    path(
        'dispatcher/control/downtime/<int:event_id>/close/',
        dispatcher_close_downtime_view,
        name='dispatcher_close_downtime',
    ),
    path(
        'dispatcher/control/card/<str:category>/<int:equipment_id>/',
        dispatcher_equipment_detail_view,
        name='dispatcher_equipment_detail',
    ),
    path('dispatcher/control/excavator/move/', dispatcher_move_excavator_view, name='dispatcher_move_excavator'),
    path('dispatcher/control/truck/assign/', dispatcher_assign_truck_view, name='dispatcher_assign_truck'),
    path('dispatcher/shift/toggle/', dispatcher_toggle_shift_view, name='dispatcher_toggle_shift'),
    path('dispatcher/assignments/<int:assignment_id>/cancel/', dispatcher_cancel_assignment_view, name='dispatcher_cancel_assignment'),
    path('dispatcher/trucks/<int:equipment_id>/trip-history/', dispatcher_trip_history_view, name='dispatcher_trip_history'),
    path('dispatcher/trips/<int:trip_id>/cancel/', dispatcher_cancel_trip_view, name='dispatcher_cancel_trip'),
    path('dispatcher/trips/<int:trip_id>/edit/', dispatcher_edit_trip_view, name='dispatcher_edit_trip'),
    path('dispatcher/trips/<int:trip_id>/complete/', dispatcher_complete_trip_view, name='dispatcher_complete_trip'),
    path('dispatcher/trucks/<int:equipment_id>/manual-trip/', dispatcher_manual_trip_view, name='dispatcher_manual_trip'),
    path('dispatcher/shifts/<int:shift_id>/service-close/', dispatcher_service_close_shift_view, name='dispatcher_service_close_shift'),
    path(
        'excavator/work/',
        operational_snapshot_view(excavator_work_view),
        name='excavator_work',
    ),
    path('excavator/work/hourly-report/', excavator_hourly_report_view, name='excavator_hourly_report'),
    path('excavator/shift/', excavator_shift_action_view, name='excavator_shift_action'),
    path('excavator/work/settings/', excavator_work_settings_view, name='excavator_work_settings'),
    path('excavator/truck-loaded/', excavator_truck_loaded_view, name='excavator_truck_loaded'),
    path('excavator/truck-loaded/cancel/', excavator_truck_loaded_cancel_view, name='excavator_truck_loaded_cancel'),
    path('excavator/downtime/', excavator_downtime_action_view, name='excavator_downtime_action'),
    path('driver/trip/<int:trip_id>/change-unload-point/', driver_change_unload_point_view, name='driver_change_unload_point'),
    path('driver/trip/<int:trip_id>/complete/', driver_complete_trip_view, name='driver_complete_trip'),
    path('api/achievements/current/', achievement_current_view, name='achievement_current'),
    path('api/achievements/<int:unlock_id>/image/', achievement_prize_image_view, name='achievement_prize_image'),
    path('api/achievements/<int:unlock_id>/download/', achievement_prize_download_view, name='achievement_prize_download'),
    path('api/achievements/<int:unlock_id>/shown/', achievement_shown_view, name='achievement_shown'),
]
