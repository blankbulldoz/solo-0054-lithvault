from .. import groups as group_service
from .response import json_data


def create(store, request):
    data = request.json()
    return json_data(store.call(group_service.create_group,
                                data.get('sessions'), data.get('name'), data.get('id'),
                                write=True), 201)


def detail(store, request, group_id):
    return json_data(store.call(group_service.detail, group_id))


def publish(store, request, group_id):
    return json_data(store.call(group_service.publish_group, group_id, physical=True))


def cancel(store, request, group_id):
    return json_data(store.call(group_service.cancel_group, group_id, write=True))
