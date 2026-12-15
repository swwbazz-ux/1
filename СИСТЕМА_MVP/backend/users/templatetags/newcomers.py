from django import template
from django.utils.html import format_html

from users.newcomers import FIRST, NEW, NEW_FEMALE, first_watches, label_for

register = template.Library()
COMPACT_LABELS = {NEW: 'Принят', NEW_FEMALE: 'Принята', FIRST: '1-я вахта'}


@register.simple_tag(takes_context=True)
def newcomer(context, employee_id, response=None, compact=False, on=None):
    if not employee_id:
        return ''
    # RequestContext is shared by "include ... only" too. Fragments rendered
    # without a request share a render context within the current template.
    scope = getattr(context, 'request', None)
    cache = vars(scope) if scope is not None else context.render_context.dicts[0]
    if '_first_watches' not in cache:
        cache['_first_watches'] = first_watches()
    label = label_for(cache['_first_watches'], employee_id, response=response, on=on)
    if not label:
        return ''
    return format_html(
        '<span class="newcomer-badge" data-newcomer="{}" title="{}">{}</span>',
        'first' if label == FIRST else 'new', label,
        COMPACT_LABELS.get(label, label) if compact else label,
    )
