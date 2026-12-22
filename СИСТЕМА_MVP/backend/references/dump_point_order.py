"""Один порядок кнопок разгрузки для всех машинистов и предпросмотра."""

import json

from users.models import AdminActionLog


ORDER_ACTION = 'dispatcher_dump_point_order'


def dump_point_positions():
    # Как в истории передачи расстановок, последняя запись содержит весь
    # снимок. Журнал оперативных событий очищается и для хранения не подходит.
    snapshot = (
        AdminActionLog.objects.filter(action_code=ORDER_ACTION)
        .order_by('-pk').values_list('new_value', flat=True).first()
    )
    if not snapshot:
        return {}
    try:
        ids = json.loads(snapshot)
    except ValueError:
        return {}
    if not isinstance(ids, list) or not all(type(pk) is int for pk in ids):
        return {}
    return {pk: index for index, pk in enumerate(ids)}


def order_dump_points(points, positions):
    # До первой перестановки сохраняем прежний порядок. Новые кнопки идут
    # в конец в порядке добавления, названия в снимке не дублируются.
    if not positions:
        return list(points)
    return sorted(points, key=lambda point: (positions.get(point.pk, len(positions)), point.pk))


def record_dump_point_order(employee, points, ordered):
    # При перемещении не меняем места скрытых кнопок. Вернув точку из
    # архива, диспетчер найдёт её в знакомой ячейке.
    active = iter(map(int, ordered))
    ids = [next(active) if point.is_active else point.pk for point in points]
    AdminActionLog.objects.create(
        actor=employee, action='Изменён порядок точек разгрузки', action_code=ORDER_ACTION,
        object_type='DumpPointOrder', object_repr='Кнопки разгрузки у машиниста',
        old_value=json.dumps([point.pk for point in points]), new_value=json.dumps(ids),
    )
