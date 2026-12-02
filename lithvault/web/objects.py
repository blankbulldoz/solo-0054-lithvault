from .. import reads, uploads, versioning
from ..config import BLOCK_LIMIT
from .input import integer
from .response import download, json_data


def open_upload(store, request):
    data = request.json()
    session = store.call(
        uploads.open_session,
        data.get('key'), data.get('count'),
        size=data.get('size'), chunks=data.get('chunks'),
        file_name=data.get('file_name'), inherit=data.get('inherit'),
        write=True)
    return json_data(session, 201)


def list_uploads(store, request):
    return json_data(store.call(uploads.list_sessions, request.query('status')))


def stage(store, request, session, number):
    return json_data(store.call(uploads.stage, session, integer(number), request.body(BLOCK_LIMIT), physical=True))


def publish(store, request, session):
    return json_data(store.call(uploads.publish, session, physical=True))


def inspect_upload(store, request, session):
    return json_data(store.call(uploads.inspect, session))


def abort(store, request, session):
    return json_data(store.call(uploads.abort, session, write=True))


def heads(store, request):
    return json_data(store.call(versioning.current))


def history(store, request):
    return json_data(store.call(versioning.history, request.query('key')))


def remove(store, request):
    data = request.json()
    return json_data(store.call(versioning.remove, data.get('key'), integer(data.get('version')), write=True))


def content(store, request):
    entry, data = store.call(reads.read_version, request.query('key'), request.number('version'),
                             request.number('start', 0), request.number('end'), physical=True)
    return download(data, f"object-{entry['id']}.bin", 'application/octet-stream', **{'X-Version': str(entry['id'])})
