import time

from .catalog import Catalog
from .volumes import Volumes


class Store:
    def __init__(self, layout, clock=time.time):
        self.volumes = Volumes(layout)
        self.catalog = Catalog(layout.catalog)
        self.clock = clock

    def now(self):
        return self.clock()

    def call(self, action, *args, write=False, physical=False):
        # Physical readers serialize with collection; their referenced bytes live outside SQLite.
        with self.catalog.session(write=write or physical) as db:
            if physical:
                return action(db, self.volumes, *args)
            return action(db, *args)
