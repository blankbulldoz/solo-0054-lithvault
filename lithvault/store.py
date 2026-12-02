from .catalog import Catalog
from .errors import Conflict
from .volumes import Volumes


class Store:
    def __init__(self, layout, guard=None, read_only=False):
        self.layout = layout
        self.volumes = Volumes(layout)
        self.catalog = Catalog(layout.catalog)
        self.guard = guard
        self.read_only = read_only

    def require_writable(self):
        """Refuse mutations when the vault is read-only or not yet accepted."""
        if self.read_only:
            raise Conflict('该容器以只读方式挂载，不接收写入')
        if self.guard is not None:
            self.guard()

    def call(self, action, *args, write=False, physical=False):
        # `write` marks operations that change metadata or block bytes; `physical`
        # only means the action needs the block roots and must serialize with
        # collection.  Reads that touch blocks (content, scrub, bundle, usage)
        # therefore keep working on a container that is not yet accepted.
        if write:
            self.require_writable()
        with self.catalog.session(write=write or physical) as db:
            if physical:
                return action(db, self.volumes, *args)
            return action(db, *args)
