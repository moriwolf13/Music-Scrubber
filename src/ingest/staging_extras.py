"""Keep unmatched artwork, booklets and notes outside verified audio deliveries."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import tempfile

from backups.coverage import SIDECARS
import mixie_archive_layout as layout
import sort


def supported(name):
    path = Path(name)
    return path.suffix.lower() in SIDECARS or path.name.casefold() in {'album_info', 'about_album'}


def _verify(folder, files):
    layout.directory(folder)
    for path in layout._files(folder):
        # _files enforces regular, unlinked files throughout the tree.
        if path.relative_to(folder).as_posix() not in files:
            raise RuntimeError(f'Unexpected file in saved extras: {path.name}')
    if sort.file_manifest(folder) != files:
        raise RuntimeError(f'Saved extras differ for {folder.name}. Keep both copies.')


@dataclass(frozen=True)
class Extras:
    destination: Path
    files: dict
    size: int
    exists: bool

    @classmethod
    def inspect(cls, backup, folder, files):
        if folder.parent != sort.original_store() or not sort._safe_name(folder.name):
            raise RuntimeError('Expected a private delivery for extras.')
        sort._validate_payload_manifest(files, case_sensitive=True)
        if not files or not all(supported(leaf) for leaf in files):
            raise RuntimeError('Unrecognized extras. Keep the original delivery.')
        target = layout.directory(backup / 'Recovery' / 'Extras' / folder.name)
        exists = os.path.lexists(target)
        if exists:
            _verify(target, files)
        return cls(target, files, sum(layout.regular(folder/n).st_size for n in files), exists)

    def verify(self):
        _verify(self.destination, self.files)

    def save(self, folder):
        """Publish only after readback. A retry can reuse a matching copy."""
        if not self.exists:
            parent = layout.directory(self.destination.parent, create=True)
            with tempfile.TemporaryDirectory(dir=parent, prefix='.saving-') as temp:
                temp = Path(temp)
                for leaf in self.files:
                    src, dest = folder / leaf, temp / leaf
                    layout.regular(src)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with src.open('rb') as source, dest.open('xb') as saved:
                        shutil.copyfileobj(source, saved, length=1024**2)
                sort._sync_payload(temp, self.files)
                _verify(temp, self.files)
                layout.rename_noreplace(temp, self.destination)
                sort._sync_directory(parent)
        self.verify()
