from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect
from django.urls import reverse

from .admin_forms import AdminDowntimeReasonForm
from .catalog_forms import is_reserved_downtime_name, lock_downtime_catalog, set_downtime_reason_active

from .models import DowntimeEvent, DowntimeReason


@admin.register(DowntimeReason)
class DowntimeReasonAdmin(admin.ModelAdmin):
    form = AdminDowntimeReasonForm
    change_form_template = 'admin/downtimes/downtimereason/change_form.html'
    fieldsets = (
        (None, {'fields': ('name', 'audience', 'short_label')}),
        ('Вид простоя', {'fields': ('equipment_state',)}),
        ('Дополнительные настройки', {'fields': AdminDowntimeReasonForm.advanced_fields, 'classes': ('collapse',)}),
    )
    list_select_related = ('equipment_type', 'equipment_state')

    def get_fieldsets(self, request, obj=None):
        if obj and not self.has_change_permission(request, obj):
            return ((None, {'fields': self.list_display}),)
        return super().get_fieldsets(request, obj)

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj and not self.has_change_permission(request, obj):
            kwargs['form'] = forms.ModelForm
        return super().get_form(request, obj, change, **kwargs)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.method == 'POST' and transaction.get_connection().in_atomic_block:
            queryset = queryset.select_for_update(of=('self',))
        return queryset

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        if request.method != 'POST':
            return super().changeform_view(request, object_id, form_url, extra_context)
        if not (self.has_change_permission(request) if object_id else self.has_add_permission(request)):
            raise PermissionDenied
        with transaction.atomic():
            lock_downtime_catalog()
            if '_reason_visibility' not in request.POST:
                return super().changeform_view(request, object_id, form_url, extra_context)
            action = request.POST['_reason_visibility']
            if action not in {'remove', 'restore'}:
                return HttpResponseBadRequest('Неизвестное действие.')
            reason = self.get_object(request, object_id) if object_id else None
            if reason is None:
                raise Http404
            if not self.has_change_permission(request, reason):
                raise PermissionDenied
            try:
                if set_downtime_reason_active(reason, action == 'restore'):
                    label = 'Причина возвращена в список.' if action == 'restore' else 'Причина убрана из списка.'
                    self.log_change(request, reason, label)
                    self.message_user(request, label)
            except ValidationError as error:
                self.message_user(request, ' '.join(error.messages), level=messages.ERROR)
        return redirect(reverse('admin:downtimes_downtimereason_change', args=[object_id]))

    def render_change_form(self, request, context, add=False, change=False, form_url='', obj=None):
        context['can_manage_reason_visibility'] = bool(
            obj and self.has_change_permission(request, obj) and (not obj.is_active or not is_reserved_downtime_name(obj.name))
        )
        return super().render_change_form(request, context, add, change, form_url, obj)

    list_display = (
        'name',
        'short_label',
        'equipment_type',
        'equipment_state',
        'show_for_truck_driver',
        'show_for_excavator_operator',
        'show_for_mechanic',
        'is_critical',
        'is_active',
    )
    search_fields = ('name', 'short_label')
    list_filter = (
        'equipment_type',
        'equipment_state',
        'show_for_truck_driver',
        'show_for_excavator_operator',
        'show_for_mechanic',
        'is_critical',
        'is_active',
    )


@admin.register(DowntimeEvent)
class DowntimeEventAdmin(admin.ModelAdmin):
    list_display = ('equipment', 'reason', 'employee', 'started_at', 'ended_at')
    search_fields = ('equipment__garage_number', 'reason__name', 'employee__full_name')
    list_filter = ('reason', 'equipment__equipment_type')

# Register your models here.
