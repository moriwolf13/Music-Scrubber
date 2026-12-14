"""Identify missing recordings before retiring an old backup.

Try whole-file SHA-256 first. For retagged FLACs, compare STREAMINFO and
the entire encoded audio stream, ignoring only the other metadata blocks.
No decoding, temporary audio files or title-based matches are involved.
"""
from collections import Counter
from pathlib import Path
import zipfile

import constants
import sort
from media.streams import flac_digest


SIDECARS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp',
            '.txt', '.md5', '.log', '.cue', '.m3u', '.m3u8',
            '.nfo', '.pdf', '.lrc', '.json', '.ini', '.sfv'}


class Coverage:
    """Index the verified library once, only if exact matching falls short."""

    def __init__(self, library, hashes):
        self.library = library
        self.hashes = hashes
        self.exact = {value for name, value in hashes.items()
                      if Path(name).suffix.lower() in constants.music_file_types}
        self.checked = {}
        self.frames = None

    def _flacs(self):
        if self.frames is None:
            print('Checking encoded FLAC audio for renamed or retagged tracks…', flush=True)
            self.frames = set()
            for name in self.hashes:
                if Path(name).suffix.lower() == '.flac':
                    with (self.library / name).open('rb') as stream:
                        digest = flac_digest(stream)
                    if digest:
                        self.frames.add(digest)
        return self.frames

    def _matches(self, name, digest, open_file):
        if digest in self.exact:
            return True
        if Path(name).suffix.lower() != '.flac':
            return False
        if digest not in self.checked:
            with open_file(name) as stream:
                frames = flac_digest(stream)
            self.checked[digest] = bool(frames and frames in self._flacs())
        return self.checked[digest]

    def covered(self, label, inventory, open_file):
        missing = []
        tracks = 0
        for name, digest in inventory.items():
            suffix = Path(name).suffix.lower()
            if suffix in constants.music_file_types:
                tracks += 1
                if not self._matches(name, digest, open_file):
                    missing.append(name)
            elif suffix not in SIDECARS:
                # In particular, never silently skip an unsupported audio format
                # or an archive nested inside a folder of otherwise known music.
                missing.append(name)
        if not tracks or missing:
            print(f'Kept {label} · {len(missing)} unmatched files, {tracks} audio files checked')
            for name in missing[:5]:
                print(f'  No verified copy: {name}')
            return False
        return True

    def same_album(self, path, inventory, files):
        """One current copy can account for just one older track in an album."""
        def audio_names(rows):
            return [name for name in rows if Path(name).suffix.lower() in constants.music_file_types]

        old, current = audio_names(inventory), audio_names(files)
        if (not old or len(old) > len(current) or any(
                name not in old and Path(name).suffix.lower() not in SIDECARS for name in inventory)):
            return False
        needed = Counter(inventory[name] for name in old)
        remaining = []
        for name in current:
            source, digest = files[name]
            if needed[digest]:
                needed[digest] -= 1
            else:
                remaining.append(source)
        if not any(needed.values()):
            return True
        available = Counter()
        for source in remaining:
            if source.suffix.lower() == '.flac':
                with source.open('rb') as stream:
                    available[flac_digest(stream)] += 1
        with zipfile.ZipFile(path) as saved:
            for name in old:
                digest = inventory[name]
                if not needed[digest]:
                    continue
                if not name.lower().endswith('.flac'):
                    return False
                with saved.open(name) as stream:
                    key = flac_digest(stream)
                if not key or not available[key]:
                    print(f'Kept {path.name} · unmatched recording {name}')
                    return False
                available[key] -= 1
                needed[digest] -= 1
        return True

    def archive(self, path, inventory):
        with zipfile.ZipFile(path) as saved:
            return self.covered(path.name, inventory, saved.open)

    def directory(self, folder, inventory):
        if len(inventory) == 1:
            name, = inventory
            if name.lower().endswith('.zip'):
                import mixie_shared_originals as shared
                try:
                    with zipfile.ZipFile(folder / name) as saved:
                        sort._zip_members(saved, enforce_limits=True, case_sensitive=True)
                        return self.covered(name, shared._zip_hashes(saved), saved.open)
                except (ValueError, zipfile.BadZipFile, NotImplementedError) as error:
                    print(f'Kept staging ZIP {name}: {error}')
                    return False
        return self.covered(folder.parent.name, inventory, lambda name: (folder / name).open('rb'))

    def original(self, path, description):
        import mixie_shared_originals as shared
        with zipfile.ZipFile(path) as saved:
            kind = description['source_kind']
            if kind == 'directory':
                return self.covered(path.name, description['sha256'], saved.open)
            if kind == 'file':
                name, = description['payload_sha256']
                return self.covered(path.name, {name: description['sha256']['original']},
                                    lambda _: saved.open('original'))
            if kind == 'zip':
                with saved.open('original.zip') as stream, zipfile.ZipFile(stream) as nested:
                    sort._zip_members(nested, enforce_limits=True, case_sensitive=True)
                    hashes = shared._zip_hashes(nested)
                    if hashes != description['payload_sha256']:
                        raise ValueError(f'Changed nested ZIP in {path}')
                    return self.covered(path.name, hashes, nested.open)
        return False
