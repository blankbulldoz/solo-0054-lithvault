from .. import placement, reclaim, usage
from .response import json_data


def measure(store, request):
    return json_data(store.call(usage.measure, store.now(), physical=True))


def heal(store, request):
    data = request.json()
    target = data.get('target')
    if not isinstance(target, str):
        target = ''
    return json_data(store.call(placement.heal, data.get('digest'), target, physical=True))


def plan(store, request):
    return json_data(store.call(reclaim.plan, store.now(), physical=True), 201)


def sweep(store, request, selected):
    return json_data(store.call(reclaim.sweep, selected, store.now(), physical=True))
