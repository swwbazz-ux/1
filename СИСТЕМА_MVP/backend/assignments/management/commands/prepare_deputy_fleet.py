"""Install the November crew-board catalogue without changing existing assignments."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from assignments.crew_categories import AUXILIARY_CATEGORIES, crew_equipment_number
from assignments.services import equipment_queryset_for_work_role
from references.models import Equipment, EquipmentType
from users.models import PersonnelPosition, ProductionSpecialization, Role


def match_number(value):
    return str(int(value)) if value.isdecimal() else value


def register_equipment(kind, numbers, *, dry_run):
    existing = list(Equipment.objects.filter(equipment_type_id=kind.pk).select_related('equipment_type'))
    missing = 0
    for number in numbers:
        if number:
            matches = [item for item in existing if match_number(crew_equipment_number(item)) == match_number(number)]
        else:
            # The workbook has one roller with no garage number.
            matches = existing
        if len(matches) > 1:
            raise CommandError(f'{kind.name} {number}: в справочнике несколько подходящих машин.')
        if matches:
            if not matches[0].is_active:
                raise CommandError(f'{kind.name} {number}: существующая машина неактивна.')
            continue
        key = number or kind.name
        if kind.name in {'Бульдозер', 'Колёсный бульдозер', 'Автогрейдер'} and number in {'1', '2', '3', '4'}:
            key = f'{kind.name} № {number}'
        if Equipment.objects.filter(equipment_type_id=kind.pk, garage_number=key).exists():
            raise CommandError(f'Номер {key} уже есть в справочнике вида «{kind.name}».')
        missing += 1
        if not dry_run:
            Equipment.objects.create(equipment_type=kind, garage_number=key)
    return missing


def register_tractor_driver(*, dry_run):
    """Offer a separate specialization without changing any employee or app access."""
    code = AUXILIARY_CATEGORIES['crew_tractor'].specialization
    name = 'Водитель тягача'
    spec = ProductionSpecialization.objects.filter(code=code).first()
    if spec and (not spec.is_active or spec.access_role_id or spec.name != name):
        raise CommandError('Проверьте существующую специализацию водителя тягача.')
    if not spec and ProductionSpecialization.objects.filter(name=name).exists():
        raise CommandError('Специализация «Водитель тягача» уже есть с другим кодом.')
    position = PersonnelPosition.objects.filter(
        code='position_003', name='Водитель автомобиля грузового', is_active=True,
    ).first()
    # Never turn an implicit single specialization into an ambiguous choice.
    if position and position.allowed_specializations.filter(is_active=True).count() < 2:
        raise CommandError('Проверьте список специализаций водителя грузового автомобиля.')
    if not dry_run:
        if not spec:
            spec = ProductionSpecialization.objects.create(code=code, name=name)
        if position:
            position.allowed_specializations.add(spec)


class Command(BaseCommand):
    help = 'Подготовить категории и технику расстановки. Тягачи берутся из действующего справочника.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--tractor-only', action='store_true',
                            help='Добавить только категорию и специализацию для существующих тягачей.')

    @transaction.atomic
    def handle(self, *args, **options):
        dry_run = options['dry_run']
        missing = 0
        categories = dict(AUXILIARY_CATEGORIES)
        if not equipment_queryset_for_work_role('crew_tractor').exists():
            if options['tractor_only']:
                raise CommandError('В справочнике нет действующей техники вида «Тягач».')
            del categories['crew_tractor']
        elif options['tractor_only']:
            categories = {'crew_tractor': categories['crew_tractor']}
        for code, category in categories.items():
            role = Role.objects.filter(code=code).first()
            if role and not role.is_active:
                raise CommandError(f'Категория {category.label} неактивна.')
            if not role and not dry_run:
                Role.objects.create(code=code, name=category.label)
        if 'crew_tractor' in categories:
            register_tractor_driver(dry_run=dry_run)
        for category in categories.values():
            name, numbers = category.equipment_type, category.numbers
            if not numbers:
                continue
            kind = EquipmentType.objects.filter(name=name).first()
            if kind and not kind.is_active:
                raise CommandError(f'Вид техники {name} неактивен.')
            if kind is None:
                kind = EquipmentType(name=name)
                if not dry_run:
                    kind.save()
            missing += register_equipment(kind, numbers, dry_run=dry_run)
        self.stdout.write(f'fleet_catalog mode={"preview" if dry_run else "apply"} missing_before={missing}')
