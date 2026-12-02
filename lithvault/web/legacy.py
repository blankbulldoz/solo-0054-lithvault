"""旧归档兼容通道的 HTTP 入口：/api/legacy/*。

与既有 /api/uploads 共用同一个 Store、SQLite 元数据事务和双盘字节布局，
只是收件身份从单一 SHA-256 扩展为旧 SHA-512 + 新 SHA-256 双身份。
"""
from .. import legacy
from .input import integer
from .response import json_data

# 一份旧清单最多 256 个条目，每条含两个十六进制摘要，JSON 体远大于默认 8 KiB。
MANIFEST_JSON_LIMIT = 262144
BATCH_JSON_LIMIT = 4 * 1024 * 1024
CREDENTIAL_JSON_LIMIT = 262144


def sign(store, request):
    payload = request.json(MANIFEST_JSON_LIMIT)
    result = store.call(legacy.sign_manifest, payload, physical=True)
    return json_data(result, 201 if result.get('created') else 200)


def sign_batch(store, request):
    payload = request.json(BATCH_JSON_LIMIT)
    result = store.call(legacy.sign_batch, payload, physical=True)
    return json_data(result, 201)


def list_manifests(store, request):
    return json_data(store.call(legacy.list_manifests, request.query('key')))


def detail(store, request, manifest_id):
    return json_data(store.call(legacy.manifest_detail, manifest_id, physical=True))


def stage_ordinal(store, request, manifest_id, ordinal):
    payload = request.body(legacy.BLOCK_LIMIT)
    return json_data(store.call(legacy.receive_ordinal, manifest_id, integer(ordinal),
                                payload, physical=True))


def receive_digest(store, request, old_digest):
    payload = request.body(legacy.BLOCK_LIMIT)
    return json_data(store.call(legacy.receive_by_old_digest, old_digest,
                                request.number('size'), payload, physical=True))


def publish(store, request, manifest_id):
    return json_data(store.call(legacy.publish_manifest, manifest_id, physical=True))


def abort(store, request, manifest_id):
    return json_data(store.call(legacy.abort_manifest, manifest_id, write=True))


def credential(store, request, manifest_id):
    return json_data(store.call(legacy.credential_for_manifest, manifest_id))


def get_credential(store, request, credential_id):
    return json_data(store.call(legacy.get_credential, credential_id))


def verify(store, request):
    payload = request.json(CREDENTIAL_JSON_LIMIT)
    if isinstance(payload, dict) and isinstance(payload.get('credential'), dict):
        package = payload['credential']
    elif isinstance(payload, dict) and isinstance(payload.get('package'), dict):
        package = payload['package']
    else:
        package = payload
    return json_data(store.call(legacy.verify_credential, package, physical=True))
