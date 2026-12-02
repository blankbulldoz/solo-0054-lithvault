import json
from urllib.parse import parse_qs, urlsplit

from ..errors import VaultError


def integer(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise VaultError('需要整数参数')
    try:
        number = int(value)
    except ValueError as exc:
        raise VaultError('需要整数参数') from exc
    if not -(2**63) <= number < 2**63:
        raise VaultError('整数参数超出范围')
    return number


class Request:
    def __init__(self, handler):
        self.handler = handler
        url = urlsplit(handler.path)
        self.path = url.path
        self.parameters = parse_qs(url.query, keep_blank_values=True)

    def query(self, name, default=None):
        return self.parameters.get(name, [default])[-1]

    def number(self, name, default=None):
        value = self.query(name, default)
        return None if value is None else integer(value)

    def body(self, limit):
        if self.handler.headers.get('Transfer-Encoding'):
            raise VaultError('请用固定长度请求体')
        value = self.handler.headers.get('Content-Length')
        if value is None:
            raise VaultError('缺少请求体长度', 411)
        length = integer(value)
        if not 0 <= length <= limit:
            raise VaultError('请求体大小超出限制', 413)
        payload = self.handler.rfile.read(length)
        if len(payload) != length:
            raise VaultError('请求体未完整接收')
        return payload

    def json(self, limit=8192):
        if self.handler.headers.get_content_type() != 'application/json':
            raise VaultError('需要 JSON 请求体', 415)
        try:
            data = json.loads(self.body(limit))
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise VaultError('JSON 请求格式无效') from exc
        if not isinstance(data, dict):
            raise VaultError('JSON 请求需要对象')
        return data
