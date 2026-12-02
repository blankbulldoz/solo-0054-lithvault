from .catalog import Catalog
from .volumes import Volumes


class Store:
    def __init__(self, layout):
        self.volumes = Volumes(layout)
        self.catalog = Catalog(layout.catalog)

    def call(self, action, *args, write=False, physical=False, **kwargs):
        # Physical readers serialize with collection; their referenced bytes live outside SQLite.
        with self.catalog.session(write=write or physical) as db:
            if physical:
                return action(db, self.volumes, *args, **kwargs)
            return action(db, *args, **kwargs)
