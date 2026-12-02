from .. import bundle, checkpoints, diff, placement, scrub
from ..errors import VaultError
from .response import download, json_data


def list_points(store, request):
    return json_data(store.call(checkpoints.list_all))


def freeze(store, request):
    return json_data(store.call(checkpoints.freeze, request.json().get('name'), write=True), 201)


def detail(store, request, selected):
    with store.catalog.session() as db:
        return json_data({**checkpoints.active(db, selected), 'objects': checkpoints.items(db, selected),
                          'locks': checkpoints.locks(db, selected),
                          'retire_requests': checkpoints.requests(db, selected)})


def request_retire(store, request, selected):
    data = request.json()
    return json_data(store.call(checkpoints.request_retire, selected, data.get('initiator'),
                                data.get('reason'), write=True), 201)


def retire_requests(store, request, selected):
    return json_data(store.call(checkpoints.requests, selected))


def retire(store, request, selected):
    return json_data(store.call(checkpoints.retire, selected, write=True))


def hold(store, request, selected):
    data = request.json()
    enabled = data.get('enabled')
    if type(enabled) is not bool:
        raise VaultError('保留锁操作需要明确启用或解除')
    return json_data(store.call(checkpoints.hold, selected, data.get('name'), enabled, write=True))


def compare(store, request):
    return json_data(store.call(diff.compare, request.number('before'), request.number('after')))


def mirror(store, request, selected):
    return json_data(store.call(placement.mirror, selected, physical=True))


def inspect(store, request, selected):
    return json_data(store.call(scrub.inspect, selected, physical=True))


def export(store, request, selected):
    data = store.call(bundle.export, selected, physical=True)
    return download(data, f'checkpoint-{selected}.zip', 'application/zip')
