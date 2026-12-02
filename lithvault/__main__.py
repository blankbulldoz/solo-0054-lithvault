import argparse
import os
import sys

from .config import Layout
from .server import Server
from .store import Store


def run_server():
    parser = argparse.ArgumentParser(description='砾仓对象存储控制台')
    parser.add_argument('--data', default=os.environ.get('LITHVAULT_DATA', '.lithvault'))
    parser.add_argument('--primary', default=os.environ.get('LITHVAULT_PRIMARY'))
    parser.add_argument('--mirror', default=os.environ.get('LITHVAULT_MIRROR'))
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8746)
    options = parser.parse_args()
    store = Store(Layout.at(options.data, options.primary, options.mirror))
    with Server((options.host, options.port), store) as service:
        print(f'砾仓 http://{options.host}:{service.server_port}', flush=True)
        try:
            service.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    # `python3 -m lithvault migrate ...` 走布局迁移 CLI；不带 migrate 子命令时启动服务。
    if len(sys.argv) > 1 and sys.argv[1] == 'migrate':
        from .migration import cli
        raise SystemExit(cli(sys.argv[2:]))
    run_server()


if __name__ == '__main__':
    main()
