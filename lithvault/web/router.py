from pathlib import Path
import re

from ..errors import Missing
from . import legacy as legacy_api
from . import maintenance, objects, snapshots
from .response import Response

STATIC = Path(__file__).resolve().parents[1] / 'static'
MIMES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8'}
API = [
    ('POST', '/uploads', objects.open_upload),
    ('GET', r'/uploads/([a-f0-9]{32})', objects.inspect_upload),
    ('PUT', r'/uploads/([a-f0-9]{32})/parts/([0-9]{1,3})', objects.stage),
    ('POST', r'/uploads/([a-f0-9]{32})/publish', objects.publish),
    ('POST', r'/uploads/([a-f0-9]{32})/abort', objects.abort),
    ('GET', '/objects', objects.heads),
    ('GET', '/objects/history', objects.history),
    ('POST', '/objects/remove', objects.remove),
    ('GET', '/objects/content', objects.content),
    ('GET', '/checkpoints', snapshots.list_points),
    ('POST', '/checkpoints', snapshots.freeze),
    ('GET', '/checkpoints/compare', snapshots.compare),
    ('GET', r'/checkpoints/([0-9]{1,18})', snapshots.detail),
    ('POST', r'/checkpoints/([0-9]{1,18})/retire', snapshots.retire),
    ('POST', r'/checkpoints/([0-9]{1,18})/holds', snapshots.hold),
    ('POST', r'/checkpoints/([0-9]{1,18})/mirror', snapshots.mirror),
    ('GET', r'/checkpoints/([0-9]{1,18})/scrub', snapshots.inspect),
    ('GET', r'/checkpoints/([0-9]{1,18})/bundle', snapshots.export),
    ('GET', '/usage', maintenance.measure),
    ('POST', '/heal', maintenance.heal),
    ('POST', '/reclaim', maintenance.plan),
    ('POST', r'/reclaim/([a-f0-9]{32})/apply', maintenance.sweep),
    # 旧归档 SHA-512 兼容通道：清单签收、双身份收件、发布与凭据复验。
    ('POST', '/legacy/manifests', legacy_api.sign),
    ('POST', '/legacy/batches', legacy_api.sign_batch),
    ('GET', '/legacy/manifests', legacy_api.list_manifests),
    ('GET', r'/legacy/manifests/([a-f0-9]{32})', legacy_api.detail),
    ('PUT', r'/legacy/manifests/([a-f0-9]{32})/parts/([0-9]{1,3})', legacy_api.stage_ordinal),
    ('POST', r'/legacy/manifests/([a-f0-9]{32})/publish', legacy_api.publish),
    ('POST', r'/legacy/manifests/([a-f0-9]{32})/abort', legacy_api.abort),
    ('GET', r'/legacy/manifests/([a-f0-9]{32})/credential', legacy_api.credential),
    ('PUT', r'/legacy/blocks/([a-f0-9]{128})', legacy_api.receive_digest),
    ('POST', '/legacy/credentials/verify', legacy_api.verify),
    ('GET', r'/legacy/credentials/([a-f0-9]{32})', legacy_api.get_credential),
]


def route(store, method, request):
    path = request.path
    if method == 'GET' and (path == '/' or re.fullmatch(r'/static/[a-z][a-z0-9-]*\.(css|js)', path)):
        file = STATIC / ('index.html' if path == '/' else path.rsplit('/', 1)[1])
        if file.is_file():
            return Response(file.read_bytes(), MIMES[file.suffix])
    for verb, pattern, action in API:
        match = re.fullmatch('/api' + pattern, path)
        if verb == method and match:
            args = [int(value) if len(value) <= 18 and value.isascii() and value.isdecimal() else value
                    for value in match.groups()]
            return action(store, request, *args)
    raise Missing('没有这个操作入口')
