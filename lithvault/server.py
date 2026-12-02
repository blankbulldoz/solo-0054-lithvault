from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import sqlite3

from .errors import VaultError
from .web.input import Request
from .web.response import json_data
from .web.router import route


class Handler(BaseHTTPRequestHandler):
    def handle_route(self):
        try:
            response = route(self.server.store, self.command, Request(self))
        except VaultError as exc:
            payload = {'error': str(exc)}
            if exc.code:
                payload['code'] = exc.code
            if exc.details is not None:
                payload['details'] = exc.details
            response = json_data(payload, exc.status)
        except (OSError, sqlite3.Error):
            logging.exception('归档仓操作失败')
            response = json_data({'error': '存储暂时不可用，请检查磁盘和元数据目录后重试'}, 503)
        self.send_response(response.status)
        self.send_header('Content-Type', response.content_type)
        self.send_header('Content-Length', str(len(response.body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(response.body)

    do_GET = do_POST = do_PUT = handle_route


class Server(ThreadingHTTPServer):
    def __init__(self, address, store):
        self.store = store
        super().__init__(address, Handler)
