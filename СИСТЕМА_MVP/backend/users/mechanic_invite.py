"""Invitations for the separate field app and review desk. Never expose a PIN."""
import re

from django.core.exceptions import ValidationError

from .access_auth import format_phone_for_display
from .excavator_machine_access import is_machine_actor
from .forms import is_valid_russian_mobile_phone, normalize_phone
from .models import Employee, EmployeeAccess

INSTALL = 'https://mechanic.driverform.ru/mechanic/install/'
OFFICE = 'https://driverform.ru/mechanic/acts/?office=1'
FIELD = 'Полевой механик'
SENIOR = 'Старший механик'


def has_mechanic_position(employee):
    position = employee.personnel_position
    return bool(position and position.is_active and re.fullmatch(
        r'(?:старший )?механик(?: по .+)?', ' '.join(position.name.casefold().split())))


def staff_problem(employee):
    """Match the isolated service's inspection_staff.eligible and unique phone."""
    if (employee.is_protected or not employee.is_active or
            employee.status not in {Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED} or
            employee.employment_type != Employee.EmploymentType.STAFF or employee.contractor_organization_id
            or is_machine_actor(employee)):
        return 'Доступ к дефектовкам выдаётся действующему штатному механику.'
    if not employee.personnel_number.strip():
        return 'Укажите табельный номер в карточке сотрудника.'
    if not employee.personnel_department_id or not employee.personnel_department.is_active:
        return 'Выберите действующее подразделение сотрудника.'
    if not has_mechanic_position(employee):
        return 'Проверьте кадровую должность. Для входа нужна должность механика или старшего механика.'
    phone = normalize_phone(employee.phone)
    if not phone.isascii() or not is_valid_russian_mobile_phone(phone):
        return 'Сохраните рабочий номер телефона сотрудника в карточке.'
    pattern = r'^\D*[78]\D*' + r'\D*'.join(phone[1:]) + r'\D*$'
    if Employee.objects.filter(
        phone__regex=pattern, is_active=True,
        status__in=(Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED),
    ).exclude(pk=employee.pk).exists():
        return 'Этот номер есть в другой карточке. Уточните телефон до выдачи доступа.'
    return ''


def check_level(employee, actor, level):
    if (level not in {'field', 'senior'} or not actor or actor.role.code != 'admin'
            or not actor.is_active or actor.status != EmployeeAccess.Status.ACTIVATED
            or actor.blocked_at or actor.deactivated_at or not actor.role.is_active):
        raise ValidationError('Проверьте вид доступа и права администратора.')
    problem = staff_problem(employee)
    if problem:
        raise ValidationError(problem)
    return level == 'senior'


def invitation(employee, item):
    problem = staff_problem(employee)
    if problem:
        return {'problem': problem}
    title = SENIOR if item.mechanic_office else FIELD
    phone = format_phone_for_display(employee.phone)
    pending = item.status == EmployeeAccess.Status.NOT_ACTIVATED
    lines = [
        f'Механическая служба · {title}',
        f'Ваш номер для входа — {phone}',
        'Установите «Механик» на Android',
        INSTALL,
        'Нажмите «Скачать приложение». Откройте файл и нажмите «Установить».',
        'Откройте «Механик», введите 10 цифр номера после +7 и нажмите «Далее».',
    ]
    if pending:
        lines.append('При первом входе придумайте свой ПИН из 6 цифр и повторите его.')
    else:
        lines.append('Введите свой действующий ПИН. Регистрироваться заново не нужно.')
    if item.mechanic_office:
        lines.extend(['Кабинет на компьютере', OFFICE, 'Войдите по тому же номеру и ПИН.'])
    return {'title': title, 'phone': phone, 'lines': lines}
