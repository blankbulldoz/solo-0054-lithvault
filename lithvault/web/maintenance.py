from .. import credential, placement, reclaim, usage
from .response import json_data


def measure(store, request):
    return json_data(store.call(usage.measure, physical=True))


def heal(store, request):
    data = request.json()
    target = data.get('target')
    if not isinstance(target, str):
        target = ''
    return json_data(store.call(placement.heal, data.get('digest'), target, physical=True))


def plan(store, request):
    return json_data(store.call(reclaim.plan, physical=True), 201)


def sweep(store, request, selected):
    return json_data(store.call(reclaim.sweep, selected, physical=True))


def attest(store, request, selected):
    return json_data(store.call(credential.issue, selected, physical=True))
