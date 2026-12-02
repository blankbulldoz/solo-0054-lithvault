from .. import migration
from ..errors import VaultError
from .response import json_data


def status(store, request):
    return json_data(store.call(migration.status, physical=True))


def start(store, request):
    data = request.json()
    direction = data.get('direction', 'up')
    if direction not in ('up', 'down'):
        raise VaultError('迁移方向 direction 只能是 up（前两位→前四位）或 down（切回前两位）')
    report = migration.run_campaign(store.catalog, store.volumes, direction)
    return json_data(report, 201)


def resume(store, request):
    return json_data(migration.resume_campaign(store.catalog, store.volumes), 200)


def rollback(store, request):
    return json_data(migration.run_campaign(store.catalog, store.volumes, 'down'), 201)
