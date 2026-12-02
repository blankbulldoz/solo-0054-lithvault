from dataclasses import dataclass, field
import json


@dataclass(frozen=True)
class Response:
    body: bytes
    content_type: str
    status: int = 200
    headers: dict = field(default_factory=dict)


def json_data(data, status=200):
    return Response(json.dumps(data, ensure_ascii=False).encode(), 'application/json; charset=utf-8', status)


def download(data, filename, content_type, **headers):
    return Response(data, content_type, headers={'Content-Disposition': f'attachment; filename="{filename}"', **headers})
