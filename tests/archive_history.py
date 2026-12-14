"""Construct retired ZIP formats to exercise migration and recovery from old receipts.

These fixtures are available only inside the offline test workspace. Production
code can read the old proofs, but never has to recreate a delivery to verify one.
"""
import hashlib
import json
import os
from pathlib import Path
import zipfile
from unittest.mock import patch

import archive
import legacy_archive
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_shared_originals as store
import sort
from support import WorkspaceCase


def original_entries(sources):
    files = {}
    descriptions = []
    for index, source in enumerate(sorted(sources, key=lambda item: (item['source_name'], item['name']))):
        # Stable, descriptive delivery labels without relying on weird downloader names.
        label = f"{index + 1:02d}-{hashlib.sha256(source['name'].encode()).hexdigest()[:10]}"
        root = Path(source['source'])
        if source['source_kind'] == 'directory':
            for relative in sorted(source['source_hashes']):
                member = f'deliveries/{label}/{relative}'
                files[member] = (root / relative, source['source_hashes'][relative])
        else:
            member = f'deliveries/{label}/{root.name}'
            files[member] = (root, source['source_hashes'][root.name])
        descriptions.append({'label': label, 'original_name': source['source_name'],
                             'source_kind': source['source_kind'],
                             'import_name': source['name'],
                             'payload_sha256': source['stage_hashes']})
    return files, {'type': 'untouched_originals', 'deliveries': descriptions}


def original_zip(root, artist, album, files, descriptor):
    assert root == 'Originals'
    path = final._root() / root / artist / (album + '.zip')
    path.parent.mkdir(parents=True, exist_ok=True)
    document = dict(version=1, artist=artist, album=album, **descriptor,
                    sha256={name: digest for name, (_, digest) in files.items()})
    with zipfile.ZipFile(path, 'x') as saved:
        saved.writestr(final.MANIFEST_NAME, json.dumps(document, sort_keys=True,
                       ensure_ascii=False, separators=(',', ':')).encode())
        for name, (source, _) in files.items():
            saved.write(source, name)
    return str(path), final._sha(path), sort.zip_manifest(path)


class SharedDeliveryHistory(WorkspaceCase):
    """Generate an installation that still has pre-upgrade shared delivery pins."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(store, 'ensure_archive', store._legacy_delivery))
        current = final._source_references
        seen = {}

        def with_deliveries(sources, claims):
            refs = current(sources, claims)
            refs['format'] = final.SHARED_ORIGINALS_FORMAT
            for source in sources:
                ref = refs['deliveries'][source['name']]
                if ref.get('unavailable'):
                    continue
                root = final._root()
                desc = store.delivery_descriptor(source)
                key = store._json(desc)
                if key in seen:
                    store.validate_archive(root, source, seen[key])
                else:
                    artist = layout.delivery_artist(source) if layout.active(root) else None
                    seen[key] = store.ensure_archive(root, source, artist=artist)
                ref['archive'] = seen[key]
            return refs

        self.stack.enter_context(patch.object(final, '_source_references', with_deliveries))


class BulkWorkflowHistory(WorkspaceCase):
    """Exercise v1 bulk cleanup and recovery with the pre-import-first menu."""

    def setUp(self):
        super().setUp()
        self.legacy_mode()

    def legacy_mode(self):
        # Old fixtures opt into the historical branch. Normal new installs
        # and all new application tests use the library-only workflow.
        self.stack.enter_context(patch.multiple(archive,
            create_verified_zip=legacy_archive.create_verified_zip,
            update_original_downloads_archive=legacy_archive.update_original_downloads_archive))
        self.stack.enter_context(patch.object(mixie, '_import_first_enabled',
            side_effect=lambda: (self.script / '.mixie-import-first.json').exists()))
