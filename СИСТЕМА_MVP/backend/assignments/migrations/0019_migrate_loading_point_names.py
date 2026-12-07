from django.db import migrations


def move_names_to_catalog(apps, schema_editor):
    db = schema_editor.connection.alias
    placement = apps.get_model('assignments', 'ExcavatorPlacement')
    points = apps.get_model('references', 'LoadingPoint').objects.using(db)
    for row in placement.objects.using(db).exclude(loading_point='').iterator():
        name = row.loading_point.strip()
        if name:
            point, _ = points.get_or_create(name=name)
            row.loading_point_ref_id = point.pk
            row.save(using=db, update_fields=['loading_point_ref'])


def restore_names(apps, schema_editor):
    db = schema_editor.connection.alias
    placement = apps.get_model('assignments', 'ExcavatorPlacement')
    rows = placement.objects.using(db).exclude(loading_point_ref=None).select_related('loading_point_ref')
    for row in rows.iterator():
        row.loading_point = row.loading_point_ref.name
        row.save(using=db, update_fields=['loading_point'])


class Migration(migrations.Migration):
    dependencies = [('assignments', '0018_loading_point_catalog')]
    operations = [migrations.RunPython(move_names_to_catalog, restore_names)]
