"""Text menu for persistent machine-local MIXIE settings.

Only writes .mixie-settings.json. It never moves, copies or deletes music.
"""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path

import mixie_config as config
import mixie_terminal as terminal


PATH_LABELS = {'inbox': 'Inbox', 'music_library': 'Music Library'}
# Display labels only. Keep the stored theme role keys stable for existing users.
THEME_ROLE_LABELS = {
    'header': 'Header',
    'accent': 'Accent',
    'gold': 'Progress & Duplicate Highlights',
    'success': 'Success',
    'warning': 'Warning',
    'error': 'Error',
    'muted': 'Muted Text',
}


def _change_directory(state, field, *, read=input, write=print):
    write(f'\nCurrent {PATH_LABELS[field]}: {state[field]}')
    write('Drag one folder into this terminal, or paste an absolute folder path.')
    write('The current directory contents will NOT be moved or deleted.')
    entry = read('New directory (blank to cancel): ')
    if not entry.strip():
        return False
    candidate = config.parse_dropped_path(entry)
    proposed = deepcopy(state)
    proposed[field] = candidate
    config.validate(proposed)
    if proposed == state:
        write('Already using this directory.')
        return False
    current = Path(state[field])
    write(f'  From: {current}')
    write(f'  To:   {candidate}')
    if field == 'music_library':
        write('IMPORTANT: This changes the destination for future imports; it does not move your existing library.')
        if current.is_dir() and any(current.iterdir()):
            write('The current Music Library is not empty. Its files will stay at the old location.')
        if any(Path(candidate).iterdir()):
            write('The destination is not empty. MIXIE will independently check output conflicts before importing.')
    else:
        write('Existing staged downloads remain in the current staging folder.')
        if any(Path(candidate).iterdir()):
            write('This directory contains existing files. Auto-Ingest will inspect them on its next run.')
    if read('Type CHANGE to save this path (or Enter to cancel): ').strip() != 'CHANGE':
        write('No changes saved.')
        return False
    config.save(proposed)
    state.clear(); state.update(proposed)
    write('Saved. Exit and relaunch MIXIE before using the new path.')
    return True


def _theme_menu(state, *, read=input, write=print):
    changed = False
    while True:
        terminal.header('Theme Colors', 'Saved colors are used after restarting MIXIE')
        for index, role in enumerate(config.DEFAULT_THEME, 1):
            write(f'{index}. {THEME_ROLE_LABELS[role]:<40} {state["theme"][role]}')
        write('  Progress & Duplicate Highlights controls progress bars and duplicate-delivery notices.')
        write('R. Restore the original purple / cyan / gold theme')
        write('0. Return to Settings')
        choice = read('Choose color or option: ').strip().upper()
        if choice == '0':
            return changed
        if choice == 'R':
            proposed = deepcopy(state)
            proposed['theme'] = dict(config.DEFAULT_THEME)
        elif choice.isdecimal() and 1 <= int(choice) <= len(config.DEFAULT_THEME):
            role = list(config.DEFAULT_THEME)[int(choice) - 1]
            entry = read(f'{THEME_ROLE_LABELS[role]} hex value (#RRGGBB, blank cancels): ').strip()
            if not entry:
                continue
            proposed = deepcopy(state)
            proposed['theme'][role] = entry
        else:
            write('Unknown option.')
            continue
        config.validate(proposed)
        if proposed == state:
            write('No change.')
            continue
        config.save(proposed)
        state.clear(); state.update(proposed)
        changed = True
        write('Theme saved; restart MIXIE to see every color updated.')


def _timeout_menu(state, *, read=input, write=print):
    write(f'Current post-ingest review prompt timeout: {state["review_timeout_seconds"]} seconds.')
    write('The timeout applies only to unattended interactive prompts, never to an active review session.')
    entry = read('Seconds (5–600; blank cancels): ').strip()
    if not entry:
        return False
    if not entry.isdecimal():
        raise ValueError('Please enter a whole number of seconds.')
    proposed = deepcopy(state)
    proposed['review_timeout_seconds'] = int(entry)
    config.validate(proposed)
    if proposed == state:
        write('Already set to that value.')
        return False
    config.save(proposed)
    state.clear(); state.update(proposed)
    write('Review prompt timeout saved.')
    return True


def settings_menu(*, read=input, write=print):
    """Return True if a directory changed and the process must terminate."""
    state = config.load()
    while True:
        terminal.header('Settings', 'Local configuration; never moves existing music')
        write(f'1. Inbox directory:        {state["inbox"]}')
        write(f'2. Music Library directory: {state["music_library"]}')
        write('3. Theme colors')
        write(f'4. Review prompt timeout: {state["review_timeout_seconds"]} seconds')
        write(f"5. Release preferences: {state['release_region']} then Worldwide, {state['recording_edit']} edit")
        write(f"6. Track filenames: {config.FILENAME_FORMATS[state['filename_format']][0]}")
        write('0. Return to Main Menu')
        choice = read('Select an option: ').strip()
        try:
            if choice == '1':
                if _change_directory(state, 'inbox', read=read, write=write):
                    return True
            elif choice == '2':
                if _change_directory(state, 'music_library', read=read, write=write):
                    return True
            elif choice == '3':
                _theme_menu(state, read=read, write=write)
            elif choice == '4':
                _timeout_menu(state, read=read, write=write)
            elif choice == '5':
                proposed = deepcopy(state)
                region = read('Two-letter region (US, GB, JP, XW for Worldwide; blank keeps current): ').strip()
                edit = read('Preferred edit (explicit or clean; blank keeps current): ').strip()
                proposed.update(release_region=region.upper() or state['release_region'],
                                recording_edit=edit.casefold() or state['recording_edit'])
                config.save(proposed)
                state = proposed
                write('Release preferences saved.')
            elif choice == '6':
                formats = list(config.FILENAME_FORMATS)
                for index, key in enumerate(formats, 1):
                    preview = config.track_stem(key, 'Caravan Palace', 'Panic', 9, 'Dramophone')
                    write(f'{index}. {config.FILENAME_FORMATS[key][0]}   {preview}.flac')
                pick = read('Choose format (blank keeps current): ').strip()
                if pick:
                    if not pick.isdecimal() or not 1 <= int(pick) <= len(formats):
                        raise ValueError('Choose a listed filename format.')
                    proposed = dict(state, filename_format=formats[int(pick)-1])
                    config.save(proposed)
                    state = proposed
            elif choice == '0':
                return False
            else:
                write('Unknown option.')
        except (OSError, ValueError, UnicodeError) as error:
            write(f'Settings unchanged: {error}')
