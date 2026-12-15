"""Вкладка испытаний и отдельная страница просмотра опубликованного отчёта."""

import hashlib
import json
import re
import secrets
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import urlsafe_base64_encode
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.views.decorators.vary import vary_on_cookie

from core.production_time import business_localtime, production_shift_bounds, production_work_date

from .dispatcher_duty import dispatcher_history_start, management_duty_access, management_duty_view
from .models import PilotJournalEntry, PilotJournalShare
from .pilot_journal_data import (
    PILOT_END, PILOT_START, SHIFT_LABELS, journal_days, mark_public_complaint_counts, public_days,
)
from .pilot_journal_export import journal_workbook_response


def date_field(label):
    return forms.DateField(
        label=label, input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={
            'type': 'date', 'min': PILOT_START.isoformat(), 'max': PILOT_END.isoformat(),
        }),
    )


class PeriodForm(forms.Form):
    date_from = date_field('С')
    date_to = date_field('По')

    def clean(self):
        data = super().clean()
        first, last = data.get('date_from'), data.get('date_to')
        if first and last and not PILOT_START <= first <= last <= PILOT_END:
            raise forms.ValidationError('Укажите даты в пределах испытаний. Начальная дата должна быть первой.')
        return data


class EntryForm(forms.ModelForm):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    class Meta:
        model = PilotJournalEntry
        fields = (
            'master_note', 'dispatcher_note', 'driver_count', 'excavator_count',
            'complaints', 'measures', 'conclusion', 'publish_summary',
        )
        labels = {
            'master_note': 'Пояснение по работе мастера',
            'dispatcher_note': 'Пояснение по работе диспетчера',
            'conclusion': 'Итог смены',
            'measures': 'Что сделали',
            'publish_summary': 'Опубликовать текст записи по постоянной ссылке',
            'driver_count': 'Водители',
            'excavator_count': 'Экскаваторщики',
        }
        widgets = {
            'master_note': forms.Textarea(attrs={'rows': 2}),
            'dispatcher_note': forms.Textarea(attrs={'rows': 2}),
            'complaints': forms.Textarea(attrs={'rows': 2}),
            'driver_count': forms.NumberInput(attrs={'aria-describedby': 'pilot-complaint-count-hint'}),
            'excavator_count': forms.NumberInput(attrs={'aria-describedby': 'pilot-complaint-count-hint'}),
            'measures': forms.Textarea(attrs={'rows': 3, 'aria-describedby': 'pilot-measures-hint'}),
            'conclusion': forms.Textarea(attrs={'rows': 4, 'aria-describedby': 'pilot-conclusion-hint'}),
            'publish_summary': forms.CheckboxInput(attrs={'aria-describedby': 'pilot-publish-hint'}),
        }


class ShareForm(forms.Form):
    duration = forms.TypedChoiceField(
        label='Срок действия', coerce=int, initial=7,
        choices=[(1, '1 день'), (7, '7 дней'), (30, '30 дней')],
    )
    summary = forms.CharField(label='Комментарий для получателя', required=False, max_length=1000,
                              widget=forms.Textarea(attrs={'rows': 3}))


def selected_period(request, now):
    today = min(PILOT_END, max(PILOT_START, production_work_date(now)))
    defaults = {'date_from': PILOT_START, 'date_to': today}
    supplied = any(key in request.GET for key in defaults)
    form = PeriodForm(request.GET if supplied else None, initial=defaults, label_suffix='')
    if supplied:
        return form, form.cleaned_data if form.is_valid() else None
    return form, defaults


def report_url(name, period, fragment=None, *, from_daily=False, **kwargs):
    query = {key: value.isoformat() for key, value in period.items()}
    if from_daily:
        query['from'] = 'daily'
    return reverse(name, kwargs=kwargs, query=query, fragment=fragment)


def period_summary(days):
    finished = [slot for day in days for slot in day['slots'] if slot['phase'] == 'finished']
    summary = {
        'finished': len(finished),
        'interventions': sum(bool(slot['interventions']) for slot in finished),
        'measures': sum(bool(slot['entry'] and slot['entry'].measures) for slot in finished),
        'conclusions': sum(bool(slot['entry'] and slot['entry'].conclusion) for slot in finished),
    }
    for role in ('master', 'dispatcher'):
        codes = [slot[f'{role}_evidence']['code'] for slot in finished]
        summary[role] = codes.count('activity')
        summary[f'{role}_opening'] = codes.count('opening')
        summary[f'{role}_unrecorded'] = codes.count('missing') + codes.count('unknown')
    return summary


def latest_report(days):
    return next((
        slot for day in days for slot in reversed(day['slots'])
        if slot['entry'] and (slot['entry'].conclusion or slot['entry'].measures)
    ), None)


@management_duty_view
def journal(request, access):
    now = timezone.now()
    period_form, period = selected_period(request, now)
    days = journal_days(**period, now=now) if period else []
    if period:
        history_from = dispatcher_history_start()
        for day in days:
            started = [slot for slot in day['slots'] if slot['editable']]
            live = next((slot for slot in started if slot['phase'] == 'live'), None)
            incomplete = next((slot for slot in started if not (slot['entry'] and slot['entry'].conclusion)), None)
            editable = live or incomplete or next(iter(started), None)
            if (started and (not history_from or day['date'] >= history_from)
                    and any(slot['dispatcher_evidence']['code'] in ('activity', 'opening', 'missing') for slot in started)):
                day['dispatcher_url'] = reverse(
                    'management_dispatcher_duty', query={'before': (day['date'] + timedelta(days=1)).isoformat()},
                    fragment=f"duty-day-{day['date']}",
                )
            if editable:
                day['edit_label'] = editable['label'].lower()
                day['edit_url'] = report_url('management_pilot_journal_edit', period,
                                             day=day['date'].isoformat(), shift=editable['kind'])
    today = production_work_date(now)
    context = {
        'latest_brief': latest_report(days),
        'access': access, 'period_form': period_form, 'days': days, 'period': period,
        'generated_at': business_localtime(now),
        'summary': period_summary(days),
        'today_url': report_url('management_pilot_journal', {'date_from': today, 'date_to': today})
        if PILOT_START <= today <= PILOT_END else '',
        'selected_date': period['date_to'] if period else production_work_date(now),
        'export_url': report_url('management_pilot_journal_export', period) if period else '',
        'share_url': report_url('management_pilot_journal_share', period) if period else '',
    }
    return render(request, 'reports/pilot_journal.html', context, status=200 if period else 400)


class DailyForm(forms.Form):
    day = date_field('Дата доклада')

    def clean_day(self):
        day = self.cleaned_data['day']
        if not PILOT_START <= day <= PILOT_END:
            raise forms.ValidationError('Дата должна входить в период испытаний.')
        return day


@management_duty_view
def daily(request, access):
    now = timezone.now()
    work_date = production_work_date(now)
    today = min(PILOT_END, max(PILOT_START, work_date))
    form = DailyForm(request.GET if 'day' in request.GET else None, initial={'day': today}, label_suffix='')
    context = {'access': access, 'form': form, 'selected_date': today,
               'journal_url': reverse('management_pilot_journal')}
    if form.is_bound and not form.is_valid():
        return render(request, 'reports/pilot_journal_daily.html', context, status=400)
    day = form.cleaned_data['day'] if form.is_bound else today
    period = {'date_from': day, 'date_to': day}
    slots = journal_days(day, day, now=now)[0]['slots']
    for slot in slots:
        if slot['editable']:
            slot['edit_url'] = reverse('management_pilot_journal_edit',
                kwargs={'day': day.isoformat(), 'shift': slot['kind']}, query={'from': 'daily'})
    context.update(
        selected_date=day, slots=slots, generated_at=business_localtime(now),
        previous_day=day - timedelta(days=1) if day > PILOT_START else None,
        next_day=day + timedelta(days=1) if day < PILOT_END else None,
        today_link=PILOT_START <= work_date <= PILOT_END and day != work_date,
        journal_url=report_url('management_pilot_journal', {
            'date_from': PILOT_START, 'date_to': day,
        }), export_url=report_url('management_pilot_journal_export', period),
        share_url=report_url('management_pilot_journal_share', period, from_daily=True),
    )
    return render(request, 'reports/pilot_journal_daily.html', context)


@management_duty_view
def export(request, access):
    now = timezone.now()
    _, period = selected_period(request, now)
    if period is None:
        return redirect('management_pilot_journal')
    return journal_workbook_response(journal_days(**period, now=now), generated_at=business_localtime(now), **period)


@require_http_methods(['GET', 'POST'])
@management_duty_access
def edit(request, access, day, shift):
    try:
        work_date = parse_date(day)
    except ValueError:
        work_date = None
    now = timezone.now()
    if (work_date is None or not PILOT_START <= work_date <= PILOT_END or shift not in SHIFT_LABELS
            or production_shift_bounds(work_date, shift)[0] > now):
        raise Http404

    _, period = selected_period(request, now)
    period = period or {'date_from': work_date, 'date_to': work_date}
    from_daily = request.GET.get('from') == 'daily'
    back_url = (reverse('management_pilot_journal_daily', query={'day': work_date.isoformat()})
                if from_daily else report_url('management_pilot_journal', period, fragment=f'day-{work_date}'))
    key = {'work_date': work_date, 'shift_type': shift}
    entry = PilotJournalEntry.objects.filter(**key).first()
    submitted = request.method == 'POST'
    form = EntryForm(request.POST if submitted else None, instance=entry,
                     initial={'revision': entry.revision if entry else 0}, label_suffix='')
    status = 200
    if submitted:
        status = 400
        if form.is_valid():
            revision = form.cleaned_data['revision']
            changes = {field: form.cleaned_data[field] for field in EntryForm.Meta.fields}
            changes.update(updated_by=access.employee, updated_at=now)
            if revision == 0:
                _, saved = PilotJournalEntry.objects.get_or_create(**key, defaults=changes)
            else:
                saved = PilotJournalEntry.objects.filter(**key, revision=revision).update(
                    **changes, revision=F('revision') + 1,
                )
            if saved:
                messages.success(request, 'Запись за смену сохранена.')
                return redirect(back_url)
            form.add_error(None, 'Запись изменилась. Откройте свежую версию перед сохранением.')
            status = 409
    tab_query = {'from': 'daily'} if from_daily else {key: value.isoformat() for key, value in period.items()}
    shift_tabs = [
        {'label': label, 'active': kind == shift, 'url': reverse(
            'management_pilot_journal_edit', kwargs={'day': work_date.isoformat(), 'shift': kind}, query=tab_query,
        )}
        for kind, label in SHIFT_LABELS.items() if production_shift_bounds(work_date, kind)[0] <= now
    ]
    slots = journal_days(work_date, work_date, now=now, include_interventions=False)[0]['slots']
    return render(request, 'reports/pilot_journal_edit.html', {
        'slot': next(slot for slot in slots if slot['kind'] == shift),
        'saved_entry': entry, 'edit_conflict': status == 409,
        'saved_at': business_localtime(entry.updated_at) if entry else None,
        'access': access, 'form': form, 'work_date': work_date, 'shift_label': SHIFT_LABELS[shift],
        'shift_tabs': shift_tabs, 'from_daily': from_daily, 'back_url': back_url, 'selected_date': work_date,
    }, status=status)


def live_token(link):
    return salted_hmac('reports.pilot_journal.live', f'{link.pk}:{link.token_digest}', algorithm='sha256').hexdigest()


def token_digest(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


@require_http_methods(['GET', 'POST'])
@management_duty_access
def share(request, access):
    now = timezone.now()
    _, period = selected_period(request, now)
    if period is None:
        return redirect('management_pilot_journal')
    from_daily = request.GET.get('from') == 'daily'
    live_links = PilotJournalShare.objects.filter(date_from=PILOT_START, expires_at__isnull=True, revoked_at__isnull=True)
    if request.method == 'POST' and request.POST.get('action') == 'enable_live':
        live_links.get_or_create(date_from=PILOT_START, defaults={
            'date_to': PILOT_END, 'days': [], 'created_by': access.employee,
            'token_digest': secrets.token_hex(32),
        })
        return redirect(report_url('management_pilot_journal_share', period, from_daily=from_daily))
    live_link = live_links.first()
    days = public_days(journal_days(**period, now=now, include_interventions=False))
    submitted = request.method == 'POST'
    form = ShareForm(request.POST if submitted else None, label_suffix='')
    preview = hashlib.sha256(json.dumps(days, sort_keys=True).encode()).hexdigest()
    context = {
        'access': access, 'form': form, 'period': period,
        'request_id': secrets.token_urlsafe(24), 'preview': preview,
        'selected_date': period['date_to'],
        'back_url': (reverse('management_pilot_journal_daily', query={'day': period['date_to'].isoformat()})
                     if from_daily else report_url('management_pilot_journal', period)),
        'from_daily': from_daily,
    }
    if live_link:
        context['live_url'] = request.build_absolute_uri(reverse(
            'pilot_journal_live', kwargs={'share_id': live_link.pk, 'token': live_token(live_link)},
        ))
        context['live_revoke_url'] = report_url('management_pilot_journal_revoke', period, from_daily=from_daily, share_id=live_link.pk)
    status = 200
    if submitted:
        status = 400
        if form.is_valid() and request.POST.get('preview', preview) != preview:
            form.add_error(None, 'Журнал изменился. Проверьте обновлённый предпросмотр перед созданием ссылки.')
            status = 409
        if form.is_valid():
            # A double submit or a browser POST replay must not create another guest link.
            request_id = request.POST.get('request_id') or secrets.token_urlsafe(24)
            token = urlsafe_base64_encode(
                salted_hmac('reports.journal.snapshot', f'{access.pk}:{request_id}', algorithm='sha256').digest()
            )
            _, created = PilotJournalShare.objects.get_or_create(
                token_digest=token_digest(token),
                defaults=dict(**period, days=days, created_by=access.employee,
                              summary=form.cleaned_data['summary'],
                              expires_at=now + timedelta(days=form.cleaned_data['duration'])),
            )
            if not created:
                messages.info(request, 'Эта ссылка уже создавалась. Проверьте список действующих ссылок.')
                return redirect(request.get_full_path())
            context['shared_url'] = request.build_absolute_uri(reverse('pilot_journal_shared', kwargs={'token': token}))
            status = 201
    context['preview_days'] = mark_public_complaint_counts(days)
    links = PilotJournalShare.objects.filter(revoked_at__isnull=True, expires_at__gt=now).order_by('-created_at')
    context['active_links'] = [
        {'link': link, 'revoke_url': report_url('management_pilot_journal_revoke', period, from_daily=from_daily, share_id=link.pk)}
        for link in links.defer('days', 'summary', 'token_digest').select_related('created_by')
    ]
    return render(request, 'reports/pilot_journal_share.html', context, status=status)


@require_POST
@management_duty_access
def revoke(request, access, share_id):
    now = timezone.now()
    updated = PilotJournalShare.objects.filter(pk=share_id, revoked_at__isnull=True).update(revoked_at=now)
    if updated:
        messages.success(request, 'Ссылка отключена.')
    _, period = selected_period(request, now)
    if period is None:
        return redirect('management_pilot_journal_share')
    return redirect(report_url('management_pilot_journal_share', period, from_daily=request.GET.get('from') == 'daily'))


@require_safe
@never_cache
@vary_on_cookie
def shared(request, token):
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise Http404
    link = get_object_or_404(
        PilotJournalShare, token_digest=token_digest(token),
        revoked_at__isnull=True, expires_at__gt=timezone.now(),
    )
    return render_guest(request, {'link': link, 'days': mark_public_complaint_counts(link.days),
                                  'date_from': link.date_from, 'date_to': link.date_to,
                                  'generated_at': business_localtime(link.created_at)})


@require_safe
@never_cache
@vary_on_cookie
def live(request, share_id, token):
    if not re.fullmatch(r'[0-9a-f]{64}', token):
        raise Http404
    link = get_object_or_404(PilotJournalShare, pk=share_id, expires_at__isnull=True, revoked_at__isnull=True)
    if not constant_time_compare(token, live_token(link)):
        raise Http404
    now = timezone.now()
    day = min(PILOT_END, production_work_date(now))
    days = journal_days(PILOT_START, day, now=now, published_only=True) if day >= PILOT_START else []
    return render_guest(request, {'live': True, 'days': days, 'summary': period_summary(days),
                                  'latest_brief': latest_report(days),
                                  'date_from': PILOT_START, 'date_to': max(PILOT_START, day),
                                  'generated_at': business_localtime(now)})


def render_guest(request, context):
    response = render(request, 'reports/pilot_journal_public.html', context)
    response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response
