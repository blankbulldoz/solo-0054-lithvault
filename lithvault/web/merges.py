from .. import merge
from ..errors import VaultError
from .response import download, json_data
import json

def list_merges(store, request):
    return json_data(store.call(merge.listing))


def preview(store, request):
    data = request.json()
    return json_data(store.call(merge.preview, data.get('base'), data.get('left'), data.get('right'),
                                data.get('name'), data.get('created_by', '值班员'), physical=True), 201)


def detail(store, request, selected):
    return json_data(store.call(merge.detail, selected))


def report(store, request, selected):
    data = store.call(merge.report, selected)
    return download(json.dumps(data, ensure_ascii=False, indent=2).encode(),
                    f'merge-{selected}.json', 'application/json')


def resolve(store, request, selected):
    data = request.json()
    return json_data(store.call(merge.resolve, selected, data.get('key'), data.get('side'),
                                data.get('reason'), write=True))


def confirm(store, request, selected):
    data = request.json()
    resolutions = data.get('resolutions')
    if resolutions is None and data.get('resolution') is not None:
        resolutions = [data['resolution']]
    if not isinstance(data.get('confirmed_by'), str):
        raise VaultError('确认人不能为空')
    return json_data(store.call(merge.confirm, selected, data.get('confirmed_by'), resolutions, physical=True))
