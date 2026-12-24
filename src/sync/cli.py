"""Text-only access to Sync. --sync-preview cannot apply a transfer."""
from dataclasses import replace
from pathlib import Path
import sys

import mixie_config
from sync.planner import preview, DANGER, WRITES
from sync.devices import card_backup, identify, preferences, profile_options
from sync.transfer import apply
from mixie_terminal import _safe


def show(plan, selected):
    if plan.options.device_backup == 'Automatic':
        print(_safe(f'Before transferring, back up non-music files under {plan.options.backup_root}'))
    for warning in plan.warnings:
        print(_safe(warning))
    for i, row in enumerate(plan.actions):
        mark = 'x' if i in selected else ' '
        print(_safe(f'{i+1:4} [{mark}] {row.kind:10} {row.target}   {row.reason}'))
    peak, deficit, incoming = plan.space(selected)
    print(f'{len(selected)} selected. Peak additional storage {peak:,} bytes. '
          f'Free {plan.free:,}. Reserve {plan.minimum:,}. Shortfall {deficit:,}. Inbox {incoming:,}.')


def prepare(service, path, profile='', overrides=None):
    data = preferences()
    device = identify(mixie_config.parse_dropped_path(path))
    opts = profile_options(data, profile)
    if profile:
        card = data['profiles'][profile]['cards'].get(device.volume)
        if (not card or card['folder'] != str(device.root.relative_to(device.mount))
                or card['player'] != device.player):
            raise ValueError('Select this card and folder in the desktop profile first.')
        trash = card['trash']
        if trash:
            trash = str(device.mount / Path(trash).relative_to(card['mount']))
        opts = replace(opts, trash=trash, empty_trash=card['empty_trash'], **card_backup(card, device.mount))
    with service.ingest_session():
        return preview(device.root, replace(opts, **(overrides or {})))


def dry_run(service, args):
    from sync.devices import MUSIC_AND_COVER, VERIFICATION
    overrides = {}
    args = list(args)
    if '--featured-titles' in args:
        args.remove('--featured-titles')
        overrides['featured_titles'] = True
    if '--music-and-cover' in args:
        args.remove('--music-and-cover')
        overrides.update(MUSIC_AND_COVER)
    if len(args) >= 2 and args[-2] == '--verification':
        overrides['verification'] = args[-1].capitalize()
        args = args[:-2]
    if len(args) not in (1, 2) or overrides.get('verification', 'Standard') not in VERIFICATION:
        raise SystemExit('Use --sync-preview FOLDER [PROFILE] [--music-and-cover] [--featured-titles] '
                         '[--verification quick|standard|deep].')
    try:
        plan = prepare(service, *args, overrides=overrides)
        show(plan, plan.selection())
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        raise SystemExit(_safe(str(exc))) from None


def menu(service):
    if not sys.stdin.isatty():
        print('Use --sync-preview FOLDER for a read-only comparison.')
        return
    path = input('Choose a mounted music folder (blank cancels): ').strip()
    if not path:
        return
    profiles = preferences()['profiles']
    name = ''
    if profiles:
        print(_safe('Profiles: ' + ', '.join(profiles)))
        name = input('Profile (blank uses global defaults): ').strip()
        if name and name not in profiles:
            raise ValueError('Unknown profile.')
    plan = prepare(service, path, name)
    selected = plan.selection()
    while True:
        show(plan, selected)
        answer = input('Toggle row numbers separated by spaces, or enter sync to continue (blank cancels): ').strip()
        if not answer:
            return
        if answer == 'sync':
            break
        for n in answer.split():
            i = int(n) - 1
            if 0 <= i < len(plan.actions) and plan.actions[i].kind in WRITES:
                selected.symmetric_difference_update({i})
    if any(plan.actions[i].kind in DANGER for i in selected):
        if input('Confirm selected replacements and permanent deletions? [y/N] ').casefold() != 'y':
            return
    report = apply(plan, selected, confirmed=True)
    print(_safe(report.text()))
    if report.discovered and not report.errors and not report.cancelled and input('Scan verified Inbox discoveries now? [y/N] ').casefold() == 'y':
        service.ingest_discoveries(report.discovered)
