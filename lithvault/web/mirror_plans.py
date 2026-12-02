"""镜像计划的 HTTP 入口：预览、执行（可 strict）。"""
from mirrorplan import lithvault_api
from .response import json_data


def preview(store, request):
    body, status = store.call(lithvault_api.preview, request.json(), physical=True)
    return json_data(body, status)


def apply(store, request, plan_id):
    data = request.json()
    strict = bool(data.get('strict', False))
    body, status = store.call(lithvault_api.apply, plan_id, strict, physical=True)
    return json_data(body, status)
