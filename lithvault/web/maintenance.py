from .. import migrate, placement, reclaim, usage
from .response import json_data


def measure(store, request):
    return json_data(store.call(usage.measure, physical=True))


def takeover(store, request):
    """Report whether this container is a verified, accepted take-over target."""
    status = migrate.takeover_status(store.layout.catalog.parent)
    status['read_only'] = store.read_only
    return json_data(status)


def heal(store, request):
    data = request.json()
    target = data.get('target')
    if not isinstance(target, str):
        target = ''
    return json_data(store.call(placement.heal, data.get('digest'), target, write=True, physical=True))


def plan(store, request):
    return json_data(store.call(reclaim.plan, write=True, physical=True), 201)


def sweep(store, request, selected):
    return json_data(store.call(reclaim.sweep, selected, write=True, physical=True))
