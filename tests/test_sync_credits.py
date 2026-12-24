"""Player-only guest credits using disposable libraries, inventories and cards."""
from dataclasses import replace
import shutil

from mutagen import File
from mutagen.id3 import TIT2, TPE1, TPE2, TRCK, TALB
from mutagen.wave import WAVE
from mutagen.aiff import AIFF

from ingest.artist_folders import group_settings
from mixie_library_merge import identical_encoded_audio
from support import WorkspaceCase, make_audio, make_cover
from sync import devices, planner, transfer
from sync.files import checksum
from tag import read_track_metadata


class PlayerCredits(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.card = self.root/'Player'
        self.card.mkdir()
        self.opts = devices.Options(reserve=1, unit='MiB', featured_titles=True)

    def track(self, artist, album_artist=None, *, album='Record', title='Song',
              path='Original/Record/Song.flac', number='1'):
        values = dict(artist=artist, title=title, album=album, tracknumber=number)
        if album_artist is not None:
            values['albumartist'] = album_artist
        return make_audio(self.library/path, **values)

    def preview(self, **options):
        return planner.preview(self.card, replace(self.opts, **options))

    def sync(self, **options):
        plan = self.preview(**options)
        report = transfer.apply(plan, confirmed=True)
        self.assertFalse(report.errors, report.text())
        self.assertEqual(report.conflicts, 0, report.text())
        return report

    def labels(self, path):
        tags = read_track_metadata(path)
        return tuple(tags[k] for k in ('artist', 'album_artist', 'title'))

    def test_update_existing_player_and_restore_original_profile(self):
        original = 'mobiius & Auxthentic'
        path = self.track(original, original, title='Hear My Voice')
        group_settings(self.library, ['Mobiius'], apply=True)
        (path.parent/'cover.png').write_bytes(make_cover()['data'])
        before = checksum(path)
        opts = dict(external_cover=True)
        self.sync(featured_titles=False, **opts)
        old = self.card/original/'Record/Hear My Voice.flac'
        copy = self.card/'Mobiius/Record/Hear My Voice (feat. Auxthentic).flac'
        self.assertEqual(checksum(old), before)
        plan = self.preview(**opts)
        self.assertEqual([a.kind for a in plan.actions], ['Update', 'Move'])
        self.assertEqual(plan.actions[0].display_artist, 'Mobiius')
        self.assertIn('Hear My Voice (feat. Auxthentic)', plan.actions[0].reason)
        self.assertTrue(old.exists())
        self.assertFalse(copy.exists())
        with self.assertRaises(ValueError):
            transfer.apply(plan)
        self.assertFalse(self.sync(mode='Add only', **opts).done)
        self.sync(**opts)
        self.assertEqual(self.labels(copy), (('Mobiius',), ('Mobiius',), ('Hear My Voice (feat. Auxthentic)',)))
        self.assertEqual(checksum(path), before)
        self.assertTrue(identical_encoded_audio(path, copy))
        self.assertTrue((copy.parent/'cover.jpg').is_file())
        self.assertFalse((self.card/original).exists())
        for mode in devices.VERIFICATION:
            self.assertFalse(self.sync(verification=mode, **opts).done)
        self.sync(featured_titles=False, **opts)
        self.assertEqual(checksum(old), before)
        self.assertFalse(copy.exists())

    def test_guest_first_group_and_multiple_features_on_one_artist(self):
        group_settings(self.library, ['Lead'], apply=True)
        songs = [
            ('Guest x LEAD', 'Guest x LEAD', 'Guest'),
            ('Guest feat. Lead', 'Guest', 'Guest'),
            ('A, lead, B', 'A, lead, B', 'A & B'),
            ('Lead (featuring A)', 'Lead', 'A'),
            ('Lead [FT. A]', 'Lead [FT. A]', 'A'),
            ('Lead ft. A feat. B', 'Lead', 'A & B'),
            ('Lead & B', 'Lead', 'B'),
            ('Lead', 'Lead feat. B', 'B'),
        ]
        for i, (credit, album_artist, guest) in enumerate(songs):
            name = f'Record {i}'
            self.track(credit, album_artist, path=f'{name}/Song.flac', album=name)
        options = dict(folders=('Track artist','Album'), filename='artist_title')
        self.sync(**options)
        self.assertEqual([p.name for p in self.card.iterdir()], ['Lead'])
        for i, (_, _, guest) in enumerate(songs):
            title = f'Song (feat. {guest})'
            song = self.card/'Lead'/f'Record {i}'/f'Lead - {title}.flac'
            self.assertEqual(self.labels(song), (('Lead',), ('Lead',), (title,)))
        self.assertFalse(self.sync(**options).done)

    def test_thirty_existing_joint_folders_converge_on_one_without_erasing_custom_files(self):
        source = self.track('mobiius & Artist 0', 'mobiius & Artist 0',
                            path='Original/0/Track.flac', album='Single 0')
        for i in range(1, 30):
            path = self.library/'Original'/str(i)/'Track.flac'
            path.parent.mkdir()
            shutil.copyfile(source, path)
            song = File(path)
            credit = f'Artist {i} x mobiius' if i % 2 else f'mobiius & Artist {i}'
            song['artist'] = song['albumartist'] = credit
            song['album'] = f'Single {i}'
            song.save()
        before = {f:checksum(f) for f in self.library.rglob('*.flac')}
        self.sync(featured_titles=False)
        self.assertEqual(len(list(self.card.iterdir())), 30)
        custom = self.card/'mobiius & Artist 0'/'notes.txt'
        custom.write_text('Keep')
        self.assertEqual(len(self.sync(featured_leads='Mobiius').done), 30)
        self.assertEqual(custom.read_text(), 'Keep')
        self.assertEqual({p.name for p in self.card.iterdir()}, {'Mobiius', custom.parent.name})
        songs = list(self.card.rglob('*.flac'))
        self.assertEqual(len(songs), 30)
        for path in songs:
            self.assertEqual(path.parent.parent.name, 'Mobiius')
            self.assertEqual(self.labels(path), (('Mobiius',), ('Mobiius',), (path.stem,)))
        self.assertEqual(before, {f:checksum(f) for f in self.library.rglob('*.flac')})
        self.assertFalse(self.preview(featured_leads='Mobiius').selection())

    def test_saved_guest_does_not_split_a_multi_track_album(self):
        self.track('Band', 'Band', title='Intro')
        self.track('Band feat. Singer', 'Band', path='Original/Record/Two.flac', number='2')
        self.sync(featured_leads='Singer')
        self.assertEqual([p.name for p in self.card.iterdir()], ['Band'])
        self.assertEqual(self.labels(self.card/'Band/Record/Song (feat. Singer).flac'),
                         (('Band',), ('Band',), ('Song (feat. Singer)',)))

    def test_clean_album_artist_or_folder_identifies_lead(self):
        self.track('Artist One & Artist Two', 'Artist One')
        self.track('Guest × Band', 'Guest × Band', path='Band/Live/Song.flac', album='Live')
        self.sync()
        for artist, album, guest in [('Artist One', 'Record', 'Artist Two'), ('Band', 'Live', 'Guest')]:
            title = f'Song (feat. {guest})'
            path = self.card/artist/album/(title+'.flac')
            self.assertEqual(self.labels(path), ((artist,), (artist,), (title,)))

    def test_player_choice_handles_unmarked_pairs_without_changing_library_groups(self):
        pair = 'Artist one & Artist two'
        self.track(pair, pair)
        self.assertIsNone(next(iter(self.preview().tracks.values())).player_tags)
        self.sync(featured_leads='Artist one; Other')
        first = self.card/'Artist one/Record/Song (feat. Artist two).flac'
        self.assertEqual(self.labels(first), (('Artist one',), ('Artist one',), ('Song (feat. Artist two)',)))
        self.sync(featured_leads='Artist two', verification='Quick')
        second = self.card/'Artist two/Record/Song (feat. Artist one).flac'
        self.assertEqual(self.labels(second), (('Artist two',), ('Artist two',), ('Song (feat. Artist one)',)))
        self.assertFalse(first.exists())
        self.assertFalse(group_settings(self.library))

    def test_existing_feature_title_and_complete_band_names(self):
        self.track('Lead & Guest', 'Lead & Guest', title='Song (feat. Guest)')
        self.track('Earth, Wind & Fire feat. Guest (DJ)', 'Earth, Wind & Fire',
                   title='Song', path='Another/Song.flac', album='Live')
        self.track('Lead ft. Guest', 'Lead', title='Song feat. Guest (VIP)',
                   path='Other/Song.flac', album='Club')
        self.sync()
        self.assertTrue((self.card/'Lead/Record/Song (feat. Guest).flac').is_file())
        self.assertTrue((self.card/'Lead/Club/Song (VIP) (feat. Guest).flac').is_file())
        self.assertTrue((self.card/'Earth, Wind & Fire/Live/Song (feat. Guest (DJ)).flac').is_file())

    def test_profile_casing_applies_to_grouped_solo_and_guest_tracks(self):
        self.track('lead', 'lead')
        self.track('lead & Guest', 'lead & Guest', path='Another/Song.flac', album='Other')
        self.sync(featured_leads='Lead')
        self.assertEqual([p.name for p in self.card.iterdir()], ['Lead'])
        self.assertEqual(self.labels(self.card/'Lead/Record/Song.flac'), (('Lead',),('Lead',),('Song',)))
        self.assertFalse(self.sync(featured_leads='Lead').done)

    def test_band_compilation_and_unrelated_album_artist(self):
        group_settings(self.library, ['Lead'], apply=True)
        for i, name in enumerate(['Earth, Wind & Fire', 'Simon & Garfunkel', 'NotLead & B', 'Lead II x B']):
            item = self.track(name, name, path=f'{i}/Song.flac')
            self.assertEqual(self.preview().tracks[str(item.relative_to(self.library))].player_tags, None)
        self.track('Lead ft. Guest', 'VARIOUS ARTISTS', path='Compilation/Song.flac')
        self.track('Lead feat. Guest', 'Composer', path='Original/Song.flac', album='Score')
        self.sync()
        for folder, album in [('Various Artists', 'Record'), ('Composer', 'Score')]:
            path = self.card/folder/album/'Song (feat. Guest).flac'
            self.assertEqual(self.labels(path), (('Lead',), (folder,), ('Song (feat. Guest)',)))

    def test_title_dedup_and_mp3_missing_albumartist(self):
        path = self.track('Lead feat. Guest', title='Song [Ft. guest] (Club Mix)', path='Live/Song.mp3')
        before = checksum(path)
        self.sync()
        title = 'Song (Club Mix) (feat. Guest)'
        copy = self.card/'Lead/Record'/(title+'.mp3')
        self.assertEqual(self.labels(copy), (('Lead',), ('Lead',), (title,)))
        self.assertTrue(identical_encoded_audio(path, copy))
        self.assertEqual(before, checksum(path))
        self.assertFalse(self.sync().done)

    def test_repeated_artist_tags_and_multiple_titles(self):
        path = self.track('Lead', 'Lead')
        song = File(path)
        song['artist'] = ['Lead', 'First', 'Second']
        song['albumartist'] = ['Lead', 'First', 'Second']
        song.save()
        self.sync(featured_titles=False)
        self.sync(verification='Quick')
        title = 'Song (feat. First & Second)'
        self.assertEqual(self.labels(self.card/'Lead/Record'/(title+'.flac')),
                         (('Lead',), ('Lead',), (title,)))
        self.assertFalse(self.sync(verification='Quick').done)
        song['title'] = ['One', 'Two']
        song.save()
        self.assertIsNone(next(iter(self.preview().tracks.values())).player_tags)

    def test_raw_id3_containers(self):
        for container, ext in [(WAVE, 'wav'), (AIFF, 'aiff')]:
            source = make_audio(self.library/('test.'+ext))
            song = container(source)
            if song.tags is None:
                song.add_tags()
            for frame, text in [(TPE1, 'One & Two'), (TPE2, 'One'), (TIT2, 'Title'),
                                (TRCK, '1'), (TALB, ext)]:
                song.tags.add(frame(encoding=3, text=[text]))
            song.save()
        self.sync()
        for ext in ('wav', 'aiff'):
            copy = self.card/'One'/ext/('Title (feat. Two).'+ext)
            self.assertEqual(self.labels(copy), (('One',), ('One',), ('Title (feat. Two)',)))

    def test_modified_or_occupied_old_copy_never_overwritten(self):
        source = self.track('Lead feat. Guest', 'Lead feat. Guest')
        self.sync(featured_titles=False)
        old = self.card/'Lead feat. Guest/Record/Song.flac'
        new = self.card/'Lead/Record/Song (feat. Guest).flac'
        new.parent.mkdir(parents=True)
        new.write_bytes(source.read_bytes())
        self.assertFalse(self.preview().selection())
        new.unlink()
        old.write_bytes(old.read_bytes()+b'edited')
        plan = self.preview(mode='Mirror')
        self.assertFalse(plan.selection())
        self.assertEqual(plan.actions[0].kind, 'Conflict')
        self.assertFalse(new.exists())

    def test_saved_rules_are_not_baked_into_quick_cache(self):
        self.track('Guest x Lead', 'Guest x Lead')
        self.sync()
        group_settings(self.library, ['Lead'], apply=True)
        plan = self.preview(verification='Quick')
        self.assertEqual(plan.actions[0].target, 'Lead/Record/Song (feat. Guest).flac')
        group_settings(self.library, ['Other'], apply=True)
        with self.assertRaisesRegex(ValueError, 'grouping changed'):
            transfer.apply(plan, confirmed=True)
        self.sync(verification='Quick')
        self.assertFalse(self.sync(verification='Quick').done)

    def test_unmanaged_renamed_export_is_not_duplicated_or_sent_to_inbox(self):
        self.track('Lead feat. Guest', 'Lead')
        self.sync()
        (self.script/'.mixie-sync'/(devices.identify(self.card).key+'.json')).unlink()
        path, = self.card.rglob('*.flac')
        path.rename(self.card/'loose.flac')
        plan = self.preview()
        self.assertEqual([a.kind for a in plan.actions], ['Replace'])
        self.assertFalse(plan.selection())

    def test_changed_library_folder_after_first_sync(self):
        label = 'Guest x Lead'
        source = self.track(label, label, path=label+'/Single/Song.flac')
        self.sync(featured_titles=False)
        group_settings(self.library, ['Lead'], apply=True)
        source.parent.parent.rename(self.library/'Lead')
        self.sync()
        new = self.card/'Lead/Record/Song (feat. Guest).flac'
        self.assertEqual([new], list(self.card.rglob('*.flac')))
        self.assertFalse(self.sync(mode='Mirror').done)

    def test_changed_track_after_library_move_gets_no_automatic_replacement(self):
        label = 'Guest x Lead'
        original = self.track(label, label, path=label+'/Single/Song.flac')
        self.sync(featured_titles=False)
        original.parent.parent.rename(self.library/'Lead')
        song = File(self.library/'Lead/Single/Song.flac')
        song['genre'] = 'Rock'
        song.save()
        plan = self.preview(mode='Mirror')
        self.assertFalse(plan.selection())
        self.assertEqual([a.kind for a in plan.actions], ['Conflict'])
