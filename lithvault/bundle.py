from io import BytesIO
import json
from zipfile import ZIP_DEFLATED, ZipFile

from .checkpoints import active, items
from .config import BUNDLE_LIMIT
from .errors import VaultError
from .identity import digest
from .reads import read_version


def export(db, volumes, selected):
    checkpoint = active(db, selected)
    entries = items(db, selected)
    if sum(row['bytes'] for row in entries) > BUNDLE_LIMIT or len(entries) > 1024:
        raise VaultError('检查点超过恢复包预算（32 MiB 或 1024 个对象）', 413)
    output = BytesIO()
    manifest = {'format': 1, 'checkpoint': checkpoint, 'objects': []}
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as archive:
        for entry in entries:
            _, data = read_version(db, volumes, entry['key'], entry['id'])
            name = f"objects/{entry['id']}.bin"
            archive.writestr(name, data)
            manifest['objects'].append({'key': entry['key'], 'version': entry['id'],
                                        'bytes': len(data), 'sha256': digest(data), 'path': name})
        archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
    return output.getvalue()
