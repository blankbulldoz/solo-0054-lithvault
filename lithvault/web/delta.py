"""差量多卷交付与离线恢复的 HTTP 入口（可信本机运维）。"""

from .. import delta
from .input import integer
from .response import json_data


def _paths(data, *names):
    values = []
    for name in names:
        value = data.get(name)
        if not isinstance(value, str) or not value.strip():
            raise delta.DeltaError(f'需要字符串参数 {name}')
        values.append(value)
    return values


def export_old_media(store, request):
    data = request.json()
    checkpoint = integer(data.get('checkpoint'))
    out, = _paths(data, 'out')
    keys = data.get('keys')
    if keys is not None and (not isinstance(keys, list)
                              or not all(isinstance(key, str) for key in keys)):
        raise delta.DeltaError('keys 必须是对象键字符串数组')
    result = store.call(delta.export_old_media, checkpoint, out, keys, physical=True)
    return json_data(result, 201)


def pack(store, request):
    data = request.json()
    before = integer(data.get('before'))
    after = integer(data.get('after'))
    cap = integer(data.get('cap'))
    old_media, out = _paths(data, 'old_media', 'out')
    if type(cap) is not int or cap <= 0:
        raise delta.DeltaError('卷上限必须是正整数字节数')
    manifest = store.call(delta.create_delivery, before, after,
                          old_media, out, cap, physical=True)
    return json_data(manifest, 201)


def verify(store, request):
    data = request.json()
    delivery, = _paths(data, 'delivery')
    report = delta.verify_delivery(delivery, data.get('old_media') or None,
                                   data.get('incoming') or None)
    return json_data(report)


def recover(store, request):
    data = request.json()
    delivery, out = _paths(data, 'delivery', 'out')
    budget = data.get('space_budget')
    if budget is not None:
        budget = integer(budget)
    try:
        receipt = delta.recover_delivery(
            delivery, data.get('old_media') or None, out,
            data.get('incoming') or None, space_budget=budget)
    except delta.DeliveryIncomplete as exc:
        return json_data({'error': str(exc), 'report': exc.report}, 409)
    except delta.SpaceBudgetExceeded as exc:
        return json_data({'error': str(exc), 'projected_peak_new_bytes': exc.projected,
                          'space_budget': exc.budget}, 413)
    return json_data(receipt, 201)
