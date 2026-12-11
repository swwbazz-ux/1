from django.urls import include, path

from .views import (
    mining_master_assignments_view,
    mining_master_assign_truck_view,
    mining_master_manifest_view,
    mining_master_service_worker_view,
    mining_master_move_excavator_view,
)
from .off_equipment_views import deputy_off_equipment_transfer_view, deputy_off_equipment_view
from .deputy_views import (
    deputy_mining_manager_export_view,
    deputy_mining_manager_import_view,
    deputy_mining_manager_housing_import_view,
    deputy_mining_manager_arrival_roster_routing_view,
    deputy_mining_manager_manifest_view,
    deputy_mining_manager_placement_view,
    deputy_placement_people,
    deputy_mining_manager_publish_view,
    deputy_mining_manager_watch_transfer_view,
    deputy_mining_manager_reports_view,
    deputy_mining_manager_service_worker_view,
    deputy_mining_manager_slot_view,
    deputy_mining_manager_swap_shifts_view,
    deputy_mining_manager_temporary_transfer_request_view,
)

urlpatterns = [
    path('', include('assignments.tablet_urls')),
    path('deputy-mining-manager.webmanifest', deputy_mining_manager_manifest_view, name='deputy_mining_manager_manifest'),
    path('deputy-mining-manager-sw.js', deputy_mining_manager_service_worker_view, name='deputy_mining_manager_service_worker'),
    path(
        'deputy-mining-manager/arrival-roster-routing/',
        deputy_mining_manager_arrival_roster_routing_view,
        name='deputy_mining_manager_arrival_roster_routing',
    ),
    path('deputy-mining-manager/api/placement/', deputy_mining_manager_placement_view,
         {'data_only': True}, name='deputy_mining_manager_placement_data'),
    path('deputy-mining-manager/', deputy_mining_manager_placement_view, name='deputy_mining_manager_placement'),
    path('deputy-mining-manager/off-equipment/', deputy_off_equipment_view, name='deputy_off_equipment'),
    path('deputy-mining-manager/off-equipment/transfer/', deputy_off_equipment_transfer_view, name='deputy_off_equipment_transfer'),
    path('deputy-mining-manager/api/people/', deputy_placement_people, name='deputy_placement_people'),
    path('deputy-mining-manager/watch-import/<int:board_id>/', deputy_mining_manager_housing_import_view,
         name='deputy_mining_manager_housing_import'),
    path('deputy-mining-manager/import/', deputy_mining_manager_import_view, name='deputy_mining_manager_import'),
    path('deputy-mining-manager/plans/<int:plan_id>/excel/', deputy_mining_manager_export_view, name='deputy_mining_manager_export'),
    path('deputy-mining-manager/slot/', deputy_mining_manager_slot_view, name='deputy_mining_manager_slot'),
    path('deputy-mining-manager/swap-shifts/', deputy_mining_manager_swap_shifts_view,
         name='deputy_mining_manager_swap_shifts'),
    path(
        'deputy-mining-manager/temporary-transfer/request/',
        deputy_mining_manager_temporary_transfer_request_view,
        name='deputy_mining_manager_temporary_transfer_request',
    ),
    path('deputy-mining-manager/watch-transfer/<int:board_id>/', deputy_mining_manager_watch_transfer_view,
         name='deputy_mining_manager_watch_transfer'),
    path('deputy-mining-manager/publish/', deputy_mining_manager_publish_view, name='deputy_mining_manager_publish'),
    path('deputy-mining-manager/reports/', deputy_mining_manager_reports_view, name='deputy_mining_manager_reports'),
    path('mining-master-manifest.webmanifest', mining_master_manifest_view, name='mining_master_manifest'),
    path('mining-master-sw.js', mining_master_service_worker_view, name='mining_master_service_worker'),
    path('mining-master/assignments/', mining_master_assignments_view, name='mining_master_assignments'),
    path('mining-master/assignments/excavator/move/', mining_master_move_excavator_view, name='mining_master_move_excavator'),
    path('mining-master/assignments/truck/assign/', mining_master_assign_truck_view, name='mining_master_assign_truck'),
]
