from collections import Counter
from datetime import date, timedelta
from types import SimpleNamespace

from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from assignments.housing_crew import housing_crew_assignment_labels
from core.production_time import production_day_bounds, production_work_date
from users.deputy_seats import SEATS, employee_seat, seat_holder, seat_revision, seat_rows
from users.excavator_machine_access import personnel_only
from users.models import DeputySeat, Employee, EmployeeAccess
from users.schedule_watches import WATCH_LABELS

from .preparation_people import preparation_employee_profiles, preparation_excluded_people, preparation_watch_people
from .models import EmployeeBedOccupancy, HousingPreparation, PhysicalBed, PhysicalRoom, SettlementResident
from .personnel_categories import resident_profile_labels
from .preparation_extensions import preparation_extension_review, preparation_extension_storage
from .turnover_rules import clock_presets
from .watch_activation import check_in_watch
from .watch_turnover import confirm_turnover, turnover_review


SHIFT_LABELS = {'day': 'День', 'night': 'Ночь'}


def responsible_employees():
    return Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE).filter(
        Q(accesses__role__code__in=('deputy_mining_manager', 'site_manager'),
          accesses__is_active=True, accesses__status=EmployeeAccess.Status.ACTIVATED)
        | Q(personnel_position__name__icontains='начальника горного участка')
        | Q(personnel_position__name__icontains='начальник горного участка') | Q(deputy_seat__isnull=False),
    ).distinct().order_by('full_name', 'pk')


class PreparationWatchField(forms.ModelChoiceField):
    def to_python(self, value):
        if isinstance(value, str) and value.startswith('seat:') and value[5:] in SEATS:
            return value[5:]
        return super().to_python(value)


class PreparationSetupForm(forms.Form):
    watch_revision = forms.CharField(widget=forms.HiddenInput, required=False, max_length=160)
    outgoing_deputy = PreparationWatchField(label='Действующая вахта', queryset=Employee.objects.none())
    incoming_deputy = PreparationWatchField(label='Следующий заезд', queryset=Employee.objects.none())
    arrival_from = forms.DateField(label='Первый день заезда', widget=forms.DateInput(attrs={'type': 'date'}))
    arrival_until = forms.DateField(label='Последний день заезда', widget=forms.DateInput(attrs={'type': 'date'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['watch_revision'].initial = seat_revision(seat_rows())
        choices = responsible_employees()
        holders = {seat: seat_holder(seat) for seat in SEATS}
        holder_ids = {holder.pk for holder in holders.values() if holder}
        permanent = [(f'seat:{seat}', f"{WATCH_LABELS[seat]} · {holder.full_name if holder else 'вакансия'}")
                     for seat, holder in holders.items()]
        manual = list(choices.exclude(pk__in=holder_ids).values_list('pk', 'full_name'))
        options = [('', 'Выберите вахту'), ('Постоянные вахты', permanent)]
        if manual:
            options.append(('Ручная карта · вахта не определена', manual))
        for field in ('outgoing_deputy', 'incoming_deputy'):
            self.fields[field].queryset = choices
            self.fields[field].choices = options

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        if data['outgoing_deputy'] == data['incoming_deputy']:
            raise ValidationError('Выберите разных руководителей для действующей и следующей вахты.')
        if data['arrival_from'] > data['arrival_until']:
            raise ValidationError('Последний день заезда должен быть не раньше первого.')
        return data


class PreparationBedForm(forms.Form):
    revision = forms.IntegerField(min_value=1)
    bed = forms.CharField(max_length=64)
    source_bed = forms.CharField(max_length=64, required=False)
    employee = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    external_resident = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    shift = forms.ChoiceField(choices=list(SHIFT_LABELS.items()), required=False)
    arrival_key = forms.CharField(max_length=32, required=False)
    arrival_revision = forms.CharField(max_length=32, required=False)


def watch_label(board, *, incoming=True):
    return board.watch_leader_name(incoming=incoming, short=True)


def _staff_on_plan(beds):
    ids = {seat['employee'] for seat in beds.values() if seat.get('employee')}
    return Employee.objects.filter(pk__in=ids, is_active=True, status=Employee.Status.ACTIVE)


def _without_departed(board, staff):
    # Never rewrite history on a read. Recheck under the board lock before a write.
    decisions = getattr(board, 'arrival_decisions', {})
    return {code: seat for code, seat in board.beds.items()
            if (seat.get('external_resident') or seat.get('employee') in staff)
            and not (seat.get('carried') and decisions.get(str(seat['employee']), {}).get('coming') is False)}


def filter_plan_residents(board):
    """Filter the in-memory working map. Archived plans are historical evidence."""
    if board.state == HousingPreparation.State.ARCHIVED:
        return
    board.beds = _without_departed(board, set(_staff_on_plan(board.beds).values_list('pk', flat=True)))


def _legacy_layout(transition):
    # Before the first activation the outgoing watch only had dated stays.
    # Read the last instant before turnover, never extend the stays themselves.
    end = production_day_bounds(transition.arrival_until)[0]
    if transition.activated_at:
        end = min(end, transition.activated_at)
    # The live manager hides predecessors as soon as a move or swap is recorded.
    # A stay closed by a later move still belonged to this watch just before end.
    rows = EmployeeBedOccupancy._base_manager.filter(
        Q(ends_at__isnull=True) | Q(ends_at__gte=end),
        Q(terminated_at__isnull=True) | Q(terminated_at__gte=end),
        Q(replaced_by_occupancy__isnull=True)
        | Q(terminated_at__gte=end, replaced_by_occupancy__starts_at__gte=end),
        starts_at__lt=end,
        replaced_by_application__isnull=True,
        physical_bed__room__dormitory__number__in=('5', '6'),
        physical_bed__room__dormitory__kind='own',
        physical_bed__room__dormitory__is_active=True,
        physical_bed__room__transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    ).values_list('physical_bed__stable_id', 'resident__employee_id', 'resident_id', 'work_shift')
    beds = {}
    for code, employee_id, resident_id, shift in rows:
        seat = {'employee': employee_id, 'shift': shift or ''}
        if not employee_id:
            seat['external_resident'] = resident_id
        beds[code] = seat
    return beds


def outgoing_watch_lists(transition, stored, moment, *, next_ids, saved=None):
    """The first outgoing watch only has dated stays, no activated preparation of its own."""
    at = production_day_bounds(transition.arrival_until)[0]
    return SimpleNamespace(
        pk=None, incoming_watch_seat=transition.outgoing_watch_seat,
        incoming_deputy=transition.outgoing_deputy, next_ids=next_ids,
        arrival_from=production_work_date(moment),
        beds=saved.beds if saved else (_legacy_layout(transition) if moment >= at else {}),
        arrival_decisions=stored.review['decisions'] if stored else {},
        revision=stored.revision if stored else 'initial',
    )


def _watch_choice(board, incoming):
    seat = board.incoming_watch_seat if incoming else board.outgoing_watch_seat
    deputy = board.incoming_deputy_id if incoming else board.outgoing_deputy_id
    return f'seat:{seat}' if seat else deputy


def _last_watch_places(previous, staff):
    """Last permanent place per returning employee, including completed stays."""
    if not previous or not previous.activated_at or not staff:
        return {}
    # Stop at the first turnover. A later move during another watch must not change this one.
    until = HousingPreparation.objects.filter(
        state__in=(HousingPreparation.State.ARCHIVED, HousingPreparation.State.ACTIVE),
        activated_at__gt=previous.activated_at,
    ).order_by('activated_at').values_list('activated_at', flat=True).first()
    if not until:
        return {}
    # A stay linked at activation may have begun earlier. Subsequent moves and swaps create
    # new rows. settled_at records the operation even when the clerk backdates starts_at.
    linked = [seat['watch_stay'] for seat in previous.beds.values() if seat.get('watch_stay')]
    # Temporary stays count on the live map only. Exclude them before choosing each
    # employee's last bed so they cannot displace either permanent assignment.
    stays = EmployeeBedOccupancy._base_manager.filter(
        Q(pk__in=linked) | Q(settled_at__gte=previous.activated_at),
        resident__employee_id__in=staff, settled_at__lt=until, replaced_by_application__isnull=True,
        assignment_type=EmployeeBedOccupancy.AssignmentType.PERMANENT,
    ).order_by('-settled_at', '-pk').values_list('resident__employee_id', 'physical_bed__stable_id')
    places = {}
    for employee, code in stays:
        places.setdefault(employee, code)
    return places


def _return_beds(active):
    # The permanent watch, not the current leader or the order of the tabs, owns its layout.
    previous = HousingPreparation.objects.filter(state=HousingPreparation.State.ARCHIVED)
    if active.outgoing_watch_seat:
        previous = previous.filter(incoming_watch_seat=active.outgoing_watch_seat)
    elif active.outgoing_deputy_id:
        previous = previous.filter(incoming_watch_seat='', incoming_deputy_id=active.outgoing_deputy_id)
    else:
        return {}
    previous = previous.order_by('-activated_at', '-pk').first()
    excluded = set()
    if previous:
        beds = previous.beds
        review = preparation_extension_review(previous, preparation_extension_storage(previous).load(), None)
        if review:
            excluded.update(row['person']['id'] for row in review['rows'] if row['listed'])
    elif not HousingPreparation.objects.filter(state=HousingPreparation.State.ARCHIVED).exists():
        beds = _legacy_layout(active)
    else:
        # Never borrow residents of a different watch when a manual pair was selected.
        return {}
    staff = set(_staff_on_plan(beds).values_list('pk', flat=True)) - excluded
    places = _last_watch_places(previous, staff)
    for code, seat in beds.items():
        if seat.get('employee') in staff:
            places.setdefault(seat['employee'], code)
    available = set(PhysicalBed.objects.filter(
        stable_id__in=places.values(), room__dormitory__number__in=('5', '6'), room__dormitory__is_active=True,
        room__dormitory__kind='own', room__transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    ).values_list('stable_id', flat=True))
    # Resolve after all moves, so an exchange keeps both people. If two people used the
    # same bed in succession, the last permanent resident takes priority over an earlier stay or plan.
    result = {}
    for employee, code in places.items():
        if code in available:
            result.setdefault(code, {'employee': employee, 'shift': '', 'carried': True})
    return result


def return_dates(active):
    # Suggestions only. Dates are confirmed by the clerk before creating a board.
    last = active.arrival_until
    end = date(last.year + (last.month == 12), last.month % 12 + 1, 14)
    return end - timedelta(days=1), end


def preparation_context(rooms, *, employee_photo_url, export_mode=None, preview_next=False, paired_export=False):
    boards = {
        board.state: board for board in HousingPreparation.objects.exclude(
            state=HousingPreparation.State.ARCHIVED,
        ).select_related('outgoing_deputy', 'incoming_deputy')
    }
    draft = boards.get(HousingPreparation.State.DRAFT)
    active = boards.get(HousingPreparation.State.ACTIVE)
    current_label = watch_label(active) if active else watch_label(draft, incoming=False) if draft else ''
    next_label = watch_label(draft) if draft else watch_label(active, incoming=False) if active else ''
    saved = active
    returning = None
    initial = {}
    return_error = False
    if not active and draft and timezone.now() >= production_day_bounds(draft.arrival_until)[0]:
        beds = _legacy_layout(draft)
        if beds:
            saved = SimpleNamespace(pk=None, beds=beds)
    if active and not draft:
        initial = {'outgoing_deputy': _watch_choice(active, True), 'incoming_deputy': _watch_choice(active, False)}
        try:
            start, end = return_dates(active)
            returning = HousingPreparation(
                incoming_watch_seat=active.outgoing_watch_seat, incoming_deputy=active.outgoing_deputy,
                arrival_from=start, arrival_until=end, beds=_return_beds(active),
            )
            if start >= production_work_date():
                initial.update(arrival_from=start.isoformat(), arrival_until=end.isoformat())
        except OSError:
            return_error = True

    layouts = [board for board in (draft, saved, returning) if board]
    employees = Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE).select_related(
        'personnel_position',
    ).in_bulk({
        seat['employee'] for board in layouts for seat in board.beds.values() if seat.get('employee')
    })
    for layout in layouts:
        layout.beds = _without_departed(layout, employees)
    if active:
        active.has_managed_stays = any(s.get('watch_managed') and s.get('employee') for s in active.beds.values())
        active.pending_checkins = sum(
            not seat.get('watch_stay') and active.arrival_decisions.get(
                str(seat.get('employee')), {},
            ).get('coming', True) is True for seat in active.beds.values()
        )
    guests = _external_cards(seat for board in layouts for seat in board.beds.values())
    assignments = housing_crew_assignment_labels([board.pk for board in boards.values()])
    export = {'watch': saved, 'return': returning, 'next': draft}.get(export_mode)
    counterpart = saved if export_mode in ('next', 'return') else (draft or returning)
    if export and export_mode != 'next':
        export.layout_title = 'Прежние места' if export_mode == 'return' else 'План вахты'
        export.layout_title += ' · ' + (next_label if export_mode == 'return' else current_label)

    def display(board, bed):
        seat = board.beds.get(bed.stable_id)
        person = _seat_display(seat, employees, guests, assignments=assignments, board_id=board.pk)
        if person and seat.get('watch_stay'):
            person['checked_in'] = True
        return person

    if layouts:
        for room in rooms:
            room.prepared_occupied = 0
            for bed in room.beds.all():
                if paired_export and counterpart:
                    bed.other_watch_place = _map_bed(bed, display(counterpart, bed), employees, employee_photo_url)
                if export or draft or returning:
                    person = display(export or draft or returning, bed)
                    bed.prepared_map_bed = _map_bed(bed, person, employees, employee_photo_url)
                    room.prepared_occupied += bool(person)
                if preview_next and (draft or returning):
                    # Only the standalone preview uses the read-only layout for the incoming watch.
                    bed.prepared_active = person
                elif saved and not export_mode:
                    bed.prepared_active = display(saved, bed)
                if returning and not export_mode:
                    bed.prepared_return = display(returning, bed)
            room.prepared_free = len(room.beds.all()) - room.prepared_occupied
    return {
        'draft': draft, 'active': active, 'current_label': current_label, 'next_label': next_label,
        'clock_presets': clock_presets(active, draft or returning),
        'saved': saved, 'returning': returning, 'return_error': return_error, 'export': export,
        'setup_form': PreparationSetupForm(initial=initial) if not draft and not export_mode else None,
    }


def _map_bed(bed, person, employees, photo_url):
    result = SimpleNamespace(stable_id=bed.stable_id, position=bed.position)
    if person:
        result.active_occupancy = SimpleNamespace(
            resident_id=(f"plan:external:{person['external_id']}" if person.get('external_id') else f"plan:{person['id']}"),
            resident=SimpleNamespace(employee_id=person['id']),
        )
        result.occupant_name = person['name']
        result.personnel_number = person['personnel_number']
        result.external_id = person.get('external_id')
        result.occupant_photo_url = photo_url(employees[person['id']]) if person['id'] else ''
        result.shift_label = person['shift_label']
        result.tooltip_shift_label = person['shift_label']
        result.category_label = person['category_label']
        result.position_label = person['position_label']
        result.organization = person.get('organization', '')
        result.tooltip_work_label = person['assignment_label']
        result.preparation_shift = person['shift']
    return result


def planned_work(slots, fallback=''):
    shifts = {shift for _, shift in slots}
    shift = next(iter(shifts)) if len(shifts) == 1 else ''
    code = next((key for key, label in SHIFT_LABELS.items() if label == shift), '')
    if not slots:
        code = fallback
    assignment = ' / '.join(dict.fromkeys(label for label, _ in slots))
    return {
        'shift': code, 'shift_label': SHIFT_LABELS.get(code, 'Смена не указана'),
        'crew_shift_label': shift, 'assignment_label': f'По плану: {assignment}' if assignment else '',
    }


def _external_cards(seats):
    ids = {seat['external_resident'] for seat in seats if seat and seat.get('external_resident')}
    return SettlementResident.objects.filter(employee__isnull=True).in_bulk(ids) if ids else {}


def _seat_display(seat, employees, guests=None, *, assignments=None, board_id=None):
    if seat and seat.get('external_resident'):
        pk = seat['external_resident']
        guest = (guests or {}).get(pk)
        name = guest.full_name if guest else 'Внешний жилец · уточните карточку'
        return {
            'id': None, 'external_id': pk, 'name': name, 'personnel_number': '',
            'initials': ''.join(part[0] for part in name.split()[:2]).upper(),
            'category_label': 'Гость', 'position_label': guest.position_title if guest else '',
            'organization': guest.organization if guest else '',
            **planned_work((), seat['shift']),
            'assignment_label': ' · '.join(filter(None, (guest.get_resident_type_display(), guest.organization))) if guest else '',
        }
    employee = employees.get(seat['employee']) if seat else None
    if employee is None:
        return None
    slots = (assignments or {}).get((board_id, employee.pk), ())
    parts = employee.full_name.split()
    return {
        'id': employee.pk, 'name': employee.full_name, 'personnel_number': employee.personnel_number or '',
        'initials': ''.join(part[0] for part in parts[:2]).upper(),
        **planned_work(slots, seat['shift']),
        **resident_profile_labels(employee),
    }


def make_preparation(*, data, access, previous_id=None):
    try:
        with transaction.atomic():
            locked = list(DeputySeat.objects.select_for_update().order_by('code'))
            fields = data.copy()
            revision = fields.pop('watch_revision', '')
            choices = (fields['outgoing_deputy'], fields['incoming_deputy'])
            permanent_selected = any(isinstance(choice, str) for choice in choices)
            if (revision or permanent_selected) and revision != seat_revision(locked):
                raise ValidationError('Назначения руководителей требуют проверки. Обновите карту и выберите вахты снова.')
            for side, choice in zip(('outgoing', 'incoming'), choices):
                if isinstance(choice, str):
                    fields[f'{side}_watch_seat'] = choice
                    fields[f'{side}_deputy'] = seat_holder(choice)
                else:
                    fields[f'{side}_watch_seat'] = employee_seat(choice)
                person = fields[f'{side}_deputy']
                fields[f'{side}_deputy_name'] = person.full_name if person else ''
            if fields['outgoing_watch_seat'] and fields['outgoing_watch_seat'] == fields['incoming_watch_seat']:
                raise ValidationError('Выберите разные вахты для действующего состава и следующего заезда.')
            if previous_id:
                active = HousingPreparation.objects.select_for_update().filter(
                    state=HousingPreparation.State.ACTIVE,
                ).first()
                target = HousingPreparation(**fields)
                if not active or str(active.pk) != str(previous_id) or any(
                    _watch_choice(active, side) != _watch_choice(target, not side) for side in (True, False)
                ):
                    raise ValidationError('Вахты изменились. Обновите карту перед переносом прежних мест.')
                try:
                    fields['beds'] = _return_beds(active)
                except OSError as error:
                    raise ValidationError('Не удалось проверить продления. Повторите перенос позже.') from error
            return HousingPreparation.objects.create(**fields, created_by=access)
    except IntegrityError as error:
        if HousingPreparation.objects.filter(state=HousingPreparation.State.DRAFT).exists():
            raise ValidationError('Карта следующего заезда уже создана. Откройте её в шапке.') from error
        raise


@transaction.atomic
def assign_preparation_bed(*, board_id, data):
    board = HousingPreparation.objects.select_for_update().filter(
        pk=board_id, state=HousingPreparation.State.DRAFT,
    ).first()
    if not board or board.revision != data['revision']:
        raise ValidationError('Карта изменилась в другой вкладке. Обновите её и повторите.')
    filter_plan_residents(board)
    code = data['bed']
    source = data['source_bed']
    bed_codes = {code, source} if source else {code}
    available = PhysicalBed.objects.filter(
        stable_id__in=bed_codes, room__dormitory__number__in=('5', '6'), room__dormitory__is_active=True,
        room__dormitory__kind='own', room__transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    ).count()
    if available != len(bed_codes):
        raise ValidationError('Койка недоступна на плане подготовки.')
    external_id = data.get('external_resident')
    if external_id and (source or data.get('employee') or data.get('arrival_key') or data.get('arrival_revision')):
        raise ValidationError('Выберите одного жильца для свободной койки.')
    if source:
        origin = board.beds.get(source)
        if not origin or source == code:
            raise ValidationError('Выберите другую койку и проверьте размещение жильца.')
        destination = board.beds.pop(code, None)
        board.beds[code] = board.beds.pop(source)
        if destination:
            board.beds[source] = destination
        employees = Employee.objects.select_related('personnel_position').in_bulk({
            seat['employee'] for seat in (origin, destination) if seat and seat.get('employee')
        })
        guests = _external_cards((origin, destination))

        board.revision += 1
        board.save(update_fields=['beds', 'revision'])
        assignments = housing_crew_assignment_labels([board.pk])
        return (
            board, _seat_display(origin, employees, guests, assignments=assignments, board_id=board.pk),
            _seat_display(destination, employees, guests, assignments=assignments, board_id=board.pk),
        )

    employee = None
    if data['employee']:
        employee = personnel_only(Employee.objects.select_related("personnel_position").filter(
            pk=data['employee'], is_active=True, status=Employee.Status.ACTIVE,
        )).first()
        if employee is None:
            raise ValidationError('Выберите действующего сотрудника из справочника.')
        decision = board.arrival_decisions.get(str(employee.pk), {})
        if decision.get('housing_reason') == 'extension_cancelled':
            raise ValidationError('Сотрудник на межвахте. Верните его в разделе «Продлёнщики».')
        if decision.get('coming') is False:
            raise ValidationError('Замначальника отметил «Не заезжает». Сначала уточните заезд.')
        if any(seat['employee'] == employee.pk for key, seat in board.beds.items() if key != code):
            raise ValidationError('Этот сотрудник уже есть на другой койке в плане.')
    current_seat = board.beds.get(code) or {}
    guest = None
    if external_id:
        guest = SettlementResident.objects.filter(
            pk=external_id, employee__isnull=True, status=SettlementResident.Status.ACTIVE,
            resident_type__in=(SettlementResident.ResidentType.CONTRACTOR, SettlementResident.ResidentType.BUSINESS_TRIP,
                               SettlementResident.ResidentType.EXTERNAL_OTHER),
        ).first()
        if not guest:
            raise ValidationError('Выберите действующую карточку внешнего жильца.')
        if current_seat and current_seat.get('external_resident') != external_id:
            raise ValidationError('Эта койка занята в плане. Выберите свободное место.')
        if any(s.get('external_resident') == external_id for k, s in board.beds.items() if k != code):
            raise ValidationError('Этому гостю уже назначена койка в плане.')
    elif employee and current_seat.get('external_resident'):
        raise ValidationError('Эта койка уже назначена внешнему жильцу.')
    arrival_key = data.get('arrival_key')
    if arrival_key:
        if not employee or (current_seat and current_seat['employee'] != employee.pk):
            raise ValidationError('Выберите свободную койку для сотрудника из списка.')
        if current_seat.get('arrival_key') and current_seat['arrival_key'] != arrival_key:
            raise ValidationError('Этот сотрудник уже связан с другой строкой списка.')
    if arrival_key and any(seat.get('arrival_key') == arrival_key for seat in board.beds.values()):
        raise ValidationError('Для этой строки уже выбрали койку.')
    if employee and current_seat.get('employee') == employee.pk:
        arrival_key = arrival_key or current_seat.get('arrival_key')
    new_seat = {'employee': employee.pk, 'shift': data['shift']} if employee else None
    if guest:
        new_seat = {'employee': None, 'external_resident': guest.pk, 'shift': data['shift']}
    if new_seat and arrival_key:
        new_seat['arrival_key'] = arrival_key
    if board.beds.get(code) != new_seat:
        if new_seat:
            board.beds[code] = new_seat
        else:
            board.beds.pop(code, None)
        board.revision += 1
        fields = ['beds', 'revision']
        # A bed chosen directly via search also resolves a pending arrival.
        if employee and board.arrival_decisions.get(str(employee.pk), {}).get('coming', True) is None:
            del board.arrival_decisions[str(employee.pk)]
            fields.append('arrival_decisions')
        board.save(update_fields=fields)
    person = _seat_display(new_seat, {employee.pk: employee}, assignments=housing_crew_assignment_labels([board.pk]),
                           board_id=board.pk) if employee else None
    if guest:
        person = _seat_display(new_seat, {}, {guest.pk: guest})
    return board, person, None


@transaction.atomic
def fill_preparation_from_excel(*, board_token, entries):
    board = HousingPreparation.objects.select_for_update().filter(state=HousingPreparation.State.DRAFT).first()
    if not board or board_token != f'{board.pk}:{board.revision}':
        raise ValidationError('Подготовительная карта изменилась. Проверьте расселение и повторите.')
    filter_plan_residents(board)
    employees = Employee.objects.filter(
        pk__in=[entry['employee_id'] for entry in entries if entry['employee_id']],
        is_active=True, status=Employee.Status.ACTIVE,
    ).in_bulk()
    available = set(PhysicalBed.objects.filter(
        stable_id__in=[entry['bed_id'] for entry in entries if entry['bed_id']],
        room__dormitory__number__in=('5', '6'), room__dormitory__is_active=True,
        room__dormitory__kind='own', room__transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    ).values_list('stable_id', flat=True))
    employee_counts = Counter(entry['employee_id'] for entry in entries if entry['employee_id'])
    bed_counts = Counter(entry['bed_id'] for entry in entries if entry['bed_id'])
    assigned = {seat['employee'] for seat in board.beds.values() if seat.get('employee')}
    shift_codes = {label: code for code, label in SHIFT_LABELS.items()}
    added = skipped = 0
    for entry in entries:
        code = entry['bed_id']
        employee = employees.get(entry['employee_id'])
        if (
            not employee or not entry['workbook_personnel_number']
            or entry['workbook_personnel_number'] != employee.personnel_number
            or (entry.get('expected_name') and entry['expected_name'] != employee.full_name)
            or board.arrival_decisions.get(str(employee.pk), {}).get('coming') is False
            or employee_counts[employee.pk] != 1 or bed_counts[code] != 1
            or code not in available or code in board.beds or employee.pk in assigned
        ):
            skipped += 1
            continue
        board.beds[code] = {'employee': employee.pk, 'shift': shift_codes.get(entry['shift'], '')}
        if entry.get('arrival_key'):
            board.beds[code]['arrival_key'] = entry['arrival_key']
        assigned.add(employee.pk)
        added += 1
    if added:
        board.revision += 1
        board.save(update_fields=['beds', 'revision'])
    return added, skipped


@transaction.atomic
def activate_preparation(*, board_id, revision, access, departure_board='', turnover=None, control=None):
    boards = list(HousingPreparation.objects.select_for_update().exclude(
        state=HousingPreparation.State.ARCHIVED,
    ).order_by('pk'))
    board = next((board for board in boards if board.pk == board_id), None)
    if board and board.state == HousingPreparation.State.ACTIVE and board.revision == revision + 1:
        return board
    if not board or board.state != HousingPreparation.State.DRAFT or board.revision != revision:
        raise ValidationError('Подготовительная карта изменилась. Откройте свежую версию.')
    filter_plan_residents(board)
    if not board.beds:
        raise ValidationError('Добавьте жильцов на подготовительную карту.')
    previous = next((b for b in boards if b.state == HousingPreparation.State.ACTIVE), None)
    if departure_board and (not previous or departure_board != f'{previous.pk}:{previous.revision}'):
        raise ValidationError('Предыдущая вахта изменилась. Проверьте карту перед выездом.')
    review = turnover_review(board, timezone.now(), lock=True)
    departed, transfers = 0, {}
    if turnover is not None:
        departed, _, transfers = confirm_turnover(board, review, turnover, control)
    elif review['departures'] or review['waves']:
        raise ValidationError('Остались временные жильцы. Перед активацией откройте сверку мест.')
    HousingPreparation.objects.filter(state=HousingPreparation.State.ACTIVE).update(
        state=HousingPreparation.State.ARCHIVED,
    )
    board.state = HousingPreparation.State.ACTIVE
    board.revision += 1
    board.activated_at = timezone.now()
    board.activated_by = access
    board.checkin_stats, board.checkin_problems = check_in_watch(
        board, actor=access, moment=board.activated_at, previous=previous,
        departures=[r['id'] for r in review['group']] if departure_board else (), transfers=transfers,
    )
    if departed:
        board.checkin_stats['departed'] = board.checkin_stats.get('departed', 0) + departed
    board.save(update_fields=['state', 'revision', 'activated_at', 'activated_by', 'beds'])
    return board
