"""Choose an artist directory independently of the printed credits on each track."""
from collections import defaultdict
import hashlib
import os
from pathlib import Path
import re
import unicodedata

import mixie_archive_layout as layout
from mixie_versions import compilation_credit, credit_key, preferred_credit
import sort

COMPILATION = 'Various Artists'

# Explicit features name a lead. Joint credits may be a band's actual name
# and need a library-specific choice before they can be split.
_FEATURE = re.compile(r'(?:\s+|(?=[(\[]))[(\[]?\s*(?:featuring|feat|ft)(?:\.\s*|\s+)(?=\S)', re.I)
_JOIN = re.compile(r'\s*[,;&×]\s*|\s+(?:and|with|x|\+|vs\.?)\s+', re.I)


def _key(name):
    return unicodedata.normalize('NFC', name).casefold()


def _valid(name):
    return (sort._safe_name(name) and not name.startswith('.') and bool(name.strip(' .'))
            and sort.safe_path_part(name) == name)


def _links_path(root):
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    return Path(sort.script_folder) / '.mixie_state' / 'artist-folders' / (key + '.json')


def _settings(root):
    path = _links_path(root)
    sort._safe_directory(path.parent, missing_ok=True)
    if not os.path.lexists(path):
        return {}, []
    data = layout.read(path)
    links = data.get('links') if isinstance(data, dict) else None
    if (not isinstance(links, dict) or data.get('library') != str(root)
            or any(not _valid(a) or not _valid(b) or _key(a) != a or _key(b) in links
                   or COMPILATION in (compilation_credit(a), compilation_credit(b))
                   for a,b in links.items())):
        raise ValueError('Invalid artist folder preferences.')
    groups = data.get('groups', [])
    if not isinstance(groups, list) or groups != checked_groups(groups, links):
        raise ValueError('Invalid artist grouping preferences.')
    return links, groups


def preferences(root):
    return _settings(root)[0]


def checked_groups(groups, links):
    result = {}
    for name in groups:
        if (not _valid(name) or compilation_credit(name) == COMPILATION or _FEATURE.search(name)
                or _key(name) in links or name.startswith('--')):
            raise ValueError(f'Choose a single valid artist folder name: {name}')
        key = credit_key(name)
        if key in result and result[key] != name:
            raise ValueError('Choose one spelling per artist folder.')
        result[key] = name
    return list(result.values())


def group_settings(root, requested=(), *, apply=False):
    """Remember selected collaboration owners only for this Music Library."""
    links, saved = _settings(root)
    groups = checked_groups([*saved, *requested], links)
    if apply and groups != saved:
        path = _links_path(root)
        sort._safe_directory(path.parent, create=True)
        sort._atomic_json(path, dict(library=str(root), links=links, groups=groups))
    return groups


def feature_parts(name):
    """Separate explicit guests without breaking up a band named in the lead."""
    lead, *features = _FEATURE.split(name)
    lead = lead.strip().rstrip(',;').rstrip() if features else lead.strip()
    # Remove the closing wrapper of "(feat. Guest)" but retain a guest's
    # own parenthetical suffix, e.g. "feat. Guest (DJ)".
    guests = []
    for match, guest in zip(_FEATURE.finditer(name), features):
        value = guest.strip()
        for opening, closing in (('(', ')'), ('[', ']')):
            if opening in match[0] and value.endswith(closing):
                value = value[:-1].strip()
        guests.append(value)
    return lead, guests


def joint_names(credit):
    """Possible members only. A separator alone cannot identify a collaboration."""
    return _JOIN.split(credit)


def credit_owner(name, groups=()):
    """Use whole artist credits only. Never match substrings or album titles."""
    lead, features = feature_parts(name)
    if not lead or compilation_credit(lead) == COMPILATION:
        return name
    if groups:
        parts = [lead, *features]
        # A configured full band name wins over any of its individual words.
        owners = {credit_key(g): g for g in groups}
        for part in parts:
            if credit_key(part) in owners:
                return owners[credit_key(part)]
            for artist in joint_names(part):
                if credit_key(artist) in owners:
                    return owners[credit_key(artist)]
    return lead if features and _valid(lead) else name


def filing_credit(root, label, *, single_credit=None):
    name = sort.safe_path_part(compilation_credit(label))
    links, groups = _settings(root)
    if _key(name) in links:
        # Check both spellings before following an explicit alias. Its catalog
        # identity must not claim the destination for other, unrelated credits.
        return _named(Path(root), name).name
    owner = credit_owner(name, groups)
    if (single_credit and groups and owner not in groups and compilation_credit(name) != COMPILATION
            and credit_key(name) == credit_key(credit_owner(single_credit))):
        # A loose single can inherit just the lead in ALBUMARTIST even when
        # ARTIST still contains the requested performer as a featured guest.
        selected = credit_owner(single_credit, groups)
        if selected in groups:
            return selected
    return owner


def _unique(matches):
    matches = set(matches)
    if len(matches) > 1:
        raise ValueError('Multiple library folders match this artist: ' + ', '.join(sorted(p.name for p in matches)))
    if matches:
        selected, = matches
        if selected.is_symlink() or not selected.is_dir():
            raise ValueError(f'Unsafe library folder: {selected}')
        return selected


def _named(root, label):
    """Resolve stable spelling and explicit preferences. Never change the disk during planning."""
    name = sort.safe_path_part(compilation_credit(label))
    if not root.is_dir():
        return root / name
    if name == COMPILATION:
        # An old capitalization is repaired by a verified maintenance operation.
        return _unique(p for p in root.iterdir() if compilation_credit(p.name) == COMPILATION) or root/name
    linked = preferences(root).get(_key(name))
    if linked:
        selected = _unique(p for p in root.iterdir() if _key(p.name) in {_key(name), _key(linked)})
        if not selected or _key(selected.name) != _key(linked):
            raise ValueError(f'Linked artist folder is missing: {linked}')
        return selected
    # Respect the user's existing spelling, including intentional artist casing.
    # Only apply previously established credit equivalences, never fuzzy names.
    preferred = sort.safe_path_part(preferred_credit(name))
    existing = _unique(p for p in root.iterdir() if _key(preferred_credit(p.name)) == _key(preferred))
    return existing or root / preferred


def checked_alias(root, source, destination):
    """Validate the requested direction and resolve each name independently."""
    if (not all(_valid(s) for s in (source, destination))
            or COMPILATION in (compilation_credit(source), compilation_credit(destination))
            or _key(source) == _key(destination)):
        raise ValueError('Choose two distinct artist folder names.')
    links, groups = _settings(root)
    if _key(source) in {_key(g) for g in groups} or credit_owner(destination, groups) != destination:
        raise ValueError('Artist folder link conflicts with an existing grouping.')
    if _key(destination) in links or _key(source) in {_key(v) for v in links.values()}:
        raise ValueError('Artist folder links cannot be chained.')
    existing = _unique(p for p in root.iterdir() if _key(p.name) == _key(destination))
    if not existing or existing.name != destination:
        raise ValueError('Choose the exact spelling of one existing destination artist folder.')
    old = _unique(p for p in root.iterdir() if _key(p.name) == _key(source))
    return old, links, groups


def link(source, destination, *, apply=False):
    """An explicit alias affects future filing only. Never rewrite printed names."""
    root = sort._safe_directory(sort.music_library_folder)
    old, links, groups = checked_alias(root, source, destination)
    if old:
        raise ValueError(f'Both artist folders exist: {old.name}, {destination}. '
                         'Preview their consolidation with --merge and leave off --apply.')
    print(f'{"Link" if apply else "Would link"} {source} → {destination} for future imports. Tags unchanged.')
    if apply:
        path = _links_path(root)
        sort._safe_directory(path.parent, create=True)
        links[_key(source)] = destination
        sort._atomic_json(path, dict(library=str(root), links=links, groups=groups))


def _catalog_folders(root, entries, identity, candidates):
    """Use only a single album artist ID with an intact prior import destination."""
    owners = defaultdict(set)
    matches = []
    for entry in entries:
        prior = (entry.get('evidence') or {}).get('folder_identity')
        if not prior or not prior.get('id'):
            continue
        matches.append((prior['id'], entry))
    # Locate this ID first. For other artists check only a possible name collision.
    for mbid, entry in sorted(matches, key=lambda pair: pair[0] != identity['id']):
        for item in (entry.get('input_map') or {}).values():
            path = Path(item['destination'])
            if not path.is_relative_to(root) or '..' in path.parts or len(path.relative_to(root).parts) < 3:
                continue
            parent = root / path.relative_to(root).parts[0]
            if compilation_credit(parent.name) == COMPILATION:
                break
            if mbid != identity['id'] and parent not in candidates and parent not in owners:
                break
            if mbid in owners.get(parent, ()):
                break
            digest = item.get('destination_sha256')
            if (not sort._is_sha256(digest) or entry.get('receipt', {}).get(str(path)) != digest
                    or not path.is_file() or path.is_symlink()):
                continue
            sort._safe_directory(path.parent)
            if sort.file_checksum(path).hex() != digest:
                continue
            owners[parent].add(mbid)
            break
    return owners


def _original_artist(root, manifest, album, target):
    """Bind an edited retest to its actual purchase, even if the artist tag changed."""
    plan = (manifest or {}).get('provenance') or {}
    if plan.get('kind') != 'organized_album' or not plan.get('tracks'):
        return None
    import mixie_full_retest as full
    import mixie_retest_report as report
    import mixie_retest as rt
    session = full.current()
    if not session:
        return None
    data = report.details(session)
    if not data.get('library_only'):
        return None
    bound = rt._json(full.session_path(session)/'occurrences.json', {})
    deliveries = {(v['name'],v['transaction']):k for k,v in bound.items()}
    parents = set()
    originals = {}
    for leaf in plan['tracks']:
        delivery, member = plan['origins'][leaf].split('/', 1)
        label = deliveries.get((delivery,plan['transactions'][delivery]))
        if not label:
            return None
        prefix = data.get('album_inputs', {}).get(label, label)
        relative = prefix + '/' + member
        parts = relative.split('/')
        if (len(parts) < 3 or not all(sort._safe_name(p) for p in parts)
                or _key(parts[1]) != _key(sort.safe_path_part(album))
                or data['hashes'].get(relative) != plan['payload_hashes'][leaf]):
            return None
        parents.add(root/parts[0])
        originals[root/relative] = plan['payload_hashes'][leaf]
    if len(parents) != 1:
        return None
    parent, = parents
    if parent == target or not parent.is_dir() or compilation_credit(parent.name) == COMPILATION:
        return None
    sort._safe_directory(parent)
    for path, digest in originals.items():
        layout.regular(path)
        if sort.file_checksum(path).hex() != digest:
            raise RuntimeError('The original library track changed during this retest.')
    return parent


def choose(root, label, *, identity=None, entries=(), manifest=None, album=None, single_credit=None):
    root = Path(root)
    owner = filing_credit(root, label, single_credit=single_credit)
    target = _named(root, owner)
    if credit_key(owner) != credit_key(sort.safe_path_part(label)):
        # A collaboration's ID and previous shared folder cannot claim the lead.
        return target
    if compilation_credit(label) == COMPILATION:
        return target
    candidates = [target] if os.path.lexists(target) else []
    if album and manifest:
        old = _original_artist(root, manifest, album, target)
        if old:
            candidates.append(old)
    if identity and credit_key(label) in {credit_key(identity['name']), credit_key(identity['credit'])}:
        for alias in (identity['name'], identity['credit']):
            known = _named(root, alias)
            if os.path.lexists(known):
                candidates.append(known)
        owners = _catalog_folders(root, entries, identity, candidates)
        candidates.extend(p for p,ids in owners.items() if identity['id'] in ids)
        if any(owners.get(p, set()) - {identity['id']} for p in candidates):
            raise ValueError('Different MusicBrainz album artists claim this folder. Choose a distinct folder.')
    return _unique(candidates) or target
