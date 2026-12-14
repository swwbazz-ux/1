"""Разовая сверка карточек по выгрузке ОУП от 13.12.2026."""
import argparse
import os
import sys
from pathlib import Path

# Одноразовые метки проверенных исходных состояний. Персональные данные остаются на сервере.
PLAN = {
  "033f06905c92736037bb4766113cf8ac1ba7689c934648714187f1a2aa3b675a": ("schedule_12", 3),
  "03aa96f202497715d7002707c83e9b898e1c113ae5c4c39db5cdd5be06705b1a": ("schedule_12", 4),
  "1af2400e6bbf4c05504db73bfdf1fe519f7a7a69f1e5038b291455e777f64758": ("schedule_12_1_2026", 1),
  "412ba1b6f24e33b2a29b10a46274321e2301b76699234f7029a71ba917ada64a": ("schedule_12", 3),
  "4ccb8fc90f131f2ce6041a0c43e367cbe156d2bc6439586071a7a3c6610c694b": ("schedule_12", 4),
  "4fdbece4b3df2c90ea2c0f66487c2381a684a04c1e6149b3308ab1d7a2766723": ("schedule_12_1_2026", 1),
  "51ed5acad1eaff4fa028d5350cb765a258478bbc9bcc7bb48ba5cb59ca0d8cbb": ("schedule_11", 2),
  "6ad0cefcdc2cce56c4e86c8afce3ef0b577d476a4603eea99dd2dac9be53d249": ("schedule_12", 3),
  "6d4e90b4fa8667ce59feff129079d4adf1d2df1980b5a55a2eb985164a350871": ("schedule_12", 4),
  "7df0a7d28f26d46da554b3894355cfbe7d1f6fd8c626c884fedc0f3111fc0f3a": ("schedule_11_1_2026", 1),
  "9a91297088c57cb2389fa93404e94cdcb0b9a17c5415b1c9149c11b95e3e0de3": ("schedule_12", 4),
  "aa9a1ae26dfd33702ed2be9e12612a48454cc2f57872054c3dbf7849f3283873": ("schedule_12", 4),
  "ad90d21a7ff8f8512a4acb2e9c8896ec162a047aaaf5a9617c3fd9a1ca4f3daa": ("schedule_12", 3),
  "bac7a14fa18e200b8b0288b637a7c4216719bfacb298c1ae0530b98d8eb04162": ("schedule_12", 4),
  "c94e66f8fddada7ced026463beb7e51ec3b4edf3bda485a37ed2dee0db5e49b6": ("schedule_12_1_2026", 2),
  "cc25db01074fa8ff8ddbe959fef60aa0e1252ea00f002eb30c1de9531f45b5c4": ("schedule_12", 3),
  "ceb94705c91e5267de652365b99ce779b15da1bd81e3fdfb58f779a9f7c1d614": ("schedule_12", 4),
  "d94d4879d280a1384a2d85275f4b5d11537c0861804075459ab0407c250214e5": ("schedule_12", 3),
  "d96e19090f0425350c3f287609e4c4276ffbe5a9aa1d644791605dcd8ccdf439": ("schedule_12", 4),
  "f1c48509df5b91ca1594223bc125ecc2da574abc84629a72c046a38debb6f49e": ("schedule_12", 3),
  "f47c8e8dc1ef6d6f733f62eb39c0bdb4ec7a039712cfc88c3f1c99fbdac85f2a": ("schedule_12", 4),
  "fe8ad75fd65cca72591316f4d7809fbd1bd08d9b5d2a94e0fbe902dc0006dae7": ("schedule_12", 3)
}
OWNER = "03aa96f202497715d7002707c83e9b898e1c113ae5c4c39db5cdd5be06705b1a"


def token(p):
    from django.utils.crypto import salted_hmac
    fields = (p.pk, p.personnel_number, p.full_name, p.birth_date, p.status, p.is_active,
              p.work_schedule_id, p.brigade_number, p.rotation, p.watch_composition_id, p.updated_at)
    return salted_hmac('oup-20261213-correction-v1', repr(fields), algorithm='sha256').hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def dependencies(ids):
    from django.db.models import Q
    from assignments.models import CrewPlanSlot, CrewOffEquipment, EquipmentAssignment
    from shifts.models import EmployeeShift, EquipmentShiftPlan, EmployeeWatchShiftChange
    from settlement.models import (EmployeeBedOccupancy, SettlementBedPreparation, HousingPreparation,
                                   WatchHousingPlan, SettlementResident, SettlementCohortMember)
    from users.models import Employee, EmployeeAccess
    emp = Q(employee_id__in=ids)
    resident = Q(resident__employee_id__in=ids)
    queries = [
        Employee.objects.filter(pk__in=ids).values(*[
            f.attname for f in Employee._meta.concrete_fields
            if f.name not in {'work_schedule', 'brigade_number', 'rotation', 'updated_at'}
        ]),
        EmployeeAccess.objects.filter(emp).values('id', 'employee_id', 'role_id', 'is_active', 'status'),
        EmployeeShift.objects.filter(emp), EmployeeWatchShiftChange.objects.filter(emp),
        EquipmentShiftPlan.objects.filter(emp), EquipmentAssignment.objects.filter(emp),
        CrewOffEquipment.objects.filter(emp),
        CrewPlanSlot.objects.filter(emp | Q(secondary_employee_id__in=ids) | Q(reported_employee_id__in=ids)
                                    | Q(baseline_employee_id__in=ids) | Q(baseline_secondary_employee_id__in=ids)
                                    | Q(baseline_reported_employee_id__in=ids)),
        SettlementResident.objects.filter(emp), SettlementCohortMember.objects.filter(resident),
        EmployeeBedOccupancy.objects.filter(resident), SettlementBedPreparation.objects.filter(resident),
        HousingPreparation.objects.all(), WatchHousingPlan.objects.all(),
    ]
    return {q.model.__name__: list((q if i < 2 else q.values()).order_by('pk')) for i, q in enumerate(queries)}


def run(apply):
    from django.db import connection, transaction
    from django.utils import timezone
    from users.models import Employee, EmployeeAccess, WorkSchedule, AdminActionLog
    from users.excavator_machine_access import personnel_only
    from users.views import _correct_employee_card_schedule, editing_own_protected_card
    from rotations.employee_watch_profile_changes import watch_profiles_on_date
    from rotations.models import EmployeeWatchProfileChange as Change
    from settlement.models import SettlementCohortMember as Member
    from settlement.watch_arrival import archives, WatchArrivalApproval, WatchArrivalDraft
    from users.watch_rules import watch_rules_on, watch_seat_for
    with transaction.atomic():
        with connection.cursor() as cur:
            if not apply:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL statement_timeout='15s'")
        people = personnel_only(Employee.objects.all()).order_by('pk')
        ids = [p.pk for p in people if token(p) in PLAN]
        require(len(ids) == len(PLAN) == 22, 'Source cards changed')
        targets = Employee.objects.filter(pk__in=ids).order_by('pk')
        if apply:
            targets = targets.select_for_update()
        cards = {token(p): p for p in targets}
        require(cards.keys() == PLAN.keys(), 'Stale card')
        owner = cards[OWNER]
        require(owner.is_protected and owner.is_active and owner.status == Employee.Status.ACTIVE
                and Employee.objects.filter(is_protected=True).count() == 1
                and (owner.work_schedule.code, owner.brigade_number) == ('schedule_12', 2)
                and PLAN[OWNER] == ('schedule_12', 4), 'Protected card mismatch')
        access = EmployeeAccess.objects.get(employee=owner, role__code='admin', role__is_active=True,
                                           is_active=True, status=EmployeeAccess.Status.ACTIVATED)
        keys = list(map(str, ids))
        require(not Change.objects.filter(employee_id__in=ids, status__in=[Change.Status.DRAFT, Change.Status.APPLIED]).exists()
                and not Member.objects.filter(resident__employee_id__in=ids,
                                               watch_profile_source_kind=Member.WatchProfileSourceKind.LEGACY_BASELINE).exists()
                and not archives().filter(snapshot__entries__has_any_keys=keys).exists()
                and not WatchArrivalApproval.objects.filter(rows__has_any_keys=keys).exists()
                and not WatchArrivalDraft.objects.filter(rows__has_any_keys=keys).exists(), 'Arrival history conflict')
        schedules = WorkSchedule.objects.filter(is_active=True, code__in={v[0] for v in PLAN.values()}).order_by('pk')
        catalog = {s.code: s for s in (schedules.select_for_update() if apply else schedules)}
        day = timezone.localdate()
        rules = watch_rules_on(day)
        for key, (code, brigade) in PLAN.items():
            s = catalog[code]
            require(1 <= brigade <= s.brigade_count and
                    len(Employee.schedule_rotation_label(s, brigade)) <= Employee._meta.get_field('rotation').max_length
                    and watch_seat_for(rules, code, str(brigade)) == 'a', 'Invalid target')
        before = dependencies(ids)
        if not apply:
            print('OUP_DRY_OK cards=22 pending=22')
            return
        start = timezone.now()
        for key, p in cards.items():
            code, brigade = PLAN[key]
            with editing_own_protected_card(access, p):
                _correct_employee_card_schedule(p, dict(work_schedule=catalog[code], brigade_number=brigade), None)
        profiles = watch_profiles_on_date(day, ids, strict=True)
        for key, p in cards.items():
            p.refresh_from_db()
            code, brigade = PLAN[key]
            profile = profiles[p.pk]
            require((p.work_schedule_id, p.brigade_number, p.rotation) == (
                catalog[code].pk, brigade, Employee.schedule_rotation_label(catalog[code], brigade))
                and (profile.schedule_code, str(profile.brigade_code), profile.watch_seat) == (code, str(brigade), 'a'),
                'Wrong resulting profile')
        log = AdminActionLog.objects.filter(created_at__gte=start, actor__isnull=True, object_type='Employee',
                                           action='Исправлены график и бригада', object_id__in=keys)
        require(sorted(log.values_list('object_id', flat=True)) == sorted(keys), 'Incomplete admin log')
        require(dependencies(ids) == before, 'Unexpected related change')
    print('OUP_APPLY_OK cards=22 audit=22 related_changes=0')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    django.setup()
    run(args.apply)
