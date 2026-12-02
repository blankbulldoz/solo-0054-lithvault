import argparse
import os

from .config import Layout
from .migrate import takeover_guard
from .server import Server
from .store import Store


def main():
    parser = argparse.ArgumentParser(description='砾仓对象存储控制台')
    parser.add_argument('--data', default=os.environ.get('LITHVAULT_DATA', '.lithvault'))
    parser.add_argument('--primary', default=os.environ.get('LITHVAULT_PRIMARY'))
    parser.add_argument('--mirror', default=os.environ.get('LITHVAULT_MIRROR'))
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8746)
    parser.add_argument('--takeover-writes', action='store_true',
                        help='只有通过 verify+accept 的接管容器才接受写入')
    options = parser.parse_args()
    layout = Layout.at(options.data, options.primary, options.mirror)
    guard = takeover_guard(options.data) if options.takeover_writes else None
    store = Store(layout, guard=guard)
    with Server((options.host, options.port), store) as service:
        print(f'砾仓 http://{options.host}:{service.server_port}', flush=True)
        try:
            service.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
