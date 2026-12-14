"""Identify missing recordings before retiring an old backup.

Try whole-file SHA-256 first. For retagged FLAC and MP3 files, compare the
complete encoded frames. Unknown formats must match byte for byte.
No decoding, temporary audio files or title-based matches are involved.
"""
from collections import Counter
from pathlib import Path
import zipfile

import constants
import sort
from media.streams import encoded_digest


SIDECARS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp',
            '.txt', '.md5', '.log', '.cue', '.m3u', '.m3u8',
            '.nfo', '.pdf', '.lrc', '.json', '.ini', '.sfv'}


class Coverage:
    """Index the verified library once, only if exact matching falls short."""

    def __init__(self, library, hashes, recovery=None):
        self.recovery = recovery
        self.library = library
        self.hashes = hashes
        self.exact = {value for name, value in hashes.items()
                      if Path(name).suffix.lower() in constants.music_file_types}
        self.checked = {}
        self.frames = {}

    def _recordings(self, suffix):
        if suffix not in self.frames:
            print(f'Checking encoded {suffix[1:].upper()} audio for renamed or retagged tracks…', flush=True)
            frames = set()
            for index, name in enumerate(self.hashes, 1):
                if self.recovery and (index == 1 or index % 25 == 0):
                    self.recovery.event(f'Indexing {suffix[1:].upper()} recordings · {index}/{len(self.hashes)}')
                if Path(name).suffix.lower() == suffix:
                    with (self.library / name).open('rb') as stream:
                        digest = encoded_digest(name, stream)
                    if digest:
                        frames.add(digest)
            self.frames[suffix] = frames
        return self.frames[suffix]

    def _matches(self, name, digest, open_file):
        if digest in self.exact:
            return True
        suffix = Path(name).suffix.lower()
        if suffix not in ('.mp3', '.flac'):
            return False
        if (suffix, digest) not in self.checked:
            with open_file(name) as stream:
                frames = encoded_digest(name, stream)
            self.checked[suffix, digest] = bool(frames and frames in self._recordings(suffix))
        return self.checked[suffix, digest]

    def covered(self, label, inventory, open_file, source=()):
        missing = []
        tracks = 0
        for index, (name, digest) in enumerate(inventory.items(), 1):
            if self.recovery and (index == 1 or index % 20 == 0):
                self.recovery.event(f'Comparing {label} · {index}/{len(inventory)}')
            suffix = Path(name).suffix.lower()
            if suffix in constants.music_file_types:
                tracks += 1
                if not self._matches(name, digest, open_file):
                    missing.append(name)
                    if self.recovery and source:
                        self.recovery.collect(source, name, digest)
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
            if source.suffix.lower() in ('.mp3', '.flac'):
                with source.open('rb') as stream:
                    available[encoded_digest(source, stream)] += 1
        with zipfile.ZipFile(path) as saved:
            for name in old:
                digest = inventory[name]
                if not needed[digest]:
                    continue
                if not name.lower().endswith(('.flac', '.mp3')):
                    return False
                with saved.open(name) as stream:
                    key = encoded_digest(name, stream)
                if not key or not available[key]:
                    print(f'Kept {path.name} · unmatched recording {name}')
                    return False
                available[key] -= 1
                needed[digest] -= 1
        return True

    def archive(self, path, inventory):
        with zipfile.ZipFile(path) as saved:
            return self.covered(path.name, inventory, saved.open, (path,))

    def directory(self, folder, inventory):
        if len(inventory) == 1:
            name, = inventory
            if name.lower().endswith('.zip'):
                import mixie_shared_originals as shared
                try:
                    with zipfile.ZipFile(folder / name) as saved:
                        sort._zip_members(saved, enforce_limits=True, case_sensitive=True)
                        return self.covered(name, shared._zip_hashes(saved), saved.open, (folder / name,))
                except (ValueError, zipfile.BadZipFile, NotImplementedError) as error:
                    print(f'Kept staging ZIP {name}: {error}')
                    return False
        return self.covered(folder.parent.name, inventory, lambda name: (folder / name).open('rb'), (folder,))

    def original(self, path, description):
        import mixie_shared_originals as shared
        with zipfile.ZipFile(path) as saved:
            kind = description['source_kind']
            if kind == 'directory':
                return self.covered(path.name, description['sha256'], saved.open, (path,))
            if kind == 'file':
                name, = description['payload_sha256']
                return self.covered(path.name, {name: description['sha256']['original']},
                                    lambda _: saved.open('original'), (path, 'original'))
            if kind == 'zip':
                with saved.open('original.zip') as stream, zipfile.ZipFile(stream) as nested:
                    sort._zip_members(nested, enforce_limits=True, case_sensitive=True)
                    hashes = shared._zip_hashes(nested)
                    if hashes != description['payload_sha256']:
                        raise ValueError(f'Changed nested ZIP in {path}')
                    return self.covered(path.name, hashes, nested.open, (path, 'original.zip'))
        return False
