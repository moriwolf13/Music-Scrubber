"""Album-only exports on a disposable, disconnected player."""
from dataclasses import replace
from unittest.mock import patch

from mutagen import File
from PIL import Image

import mixie
import sort
from mixie_library_merge import identical_encoded_audio
from support import WorkspaceCase, make_audio, make_cover
from sync import cli, devices, planner, transfer
from sync.files import checksum
from test_staged_completion import StagedFixture


class MusicAndCover(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.player = self.root / 'Player'
        self.player.mkdir()
        self.options = devices.Options(**devices.MUSIC_AND_COVER, reserve=1, unit='MiB')

    def sync(self, opts=None):
        plan = planner.preview(self.player, opts or self.options)
        report = transfer.apply(plan, confirmed=True)
        self.assertEqual([], report.errors, report.text())
        return report

    def test_compilation_combines_discs_converts_one_cover_and_leaves_extras_alone(self):
        folder = self.library / 'VARIOUS ARTISTS' / 'For One Night Only'
        for disc, title, artist in ((1, 'Authority', 'Solo'), (2, 'Chaos Control', 'Group')):
            make_audio(folder / f'Disc {disc}' / '01 old title.flac', album=folder.name,
                       tracknumber=1, discnumber=f'{disc}/2', title=title, artist=artist,
                       albumartist='VARIOUS ARTISTS' if disc == 1 else 'Various Artists')
        (folder / 'Cover.PNG').write_bytes(make_cover()['data'])
        for other in ('sleeve.pdf', 'rip.log', 'Disc 1/session.cue', 'lyrics.lrc', 'back.jpg'):
            (folder / other).write_bytes(b'unrelated')
        sources = {p: checksum(p) for p in folder.rglob('*') if p.is_file()}
        self.assertEqual(3, len(self.sync().done))
        album = self.player / folder.name
        self.assertEqual([album], list(self.player.iterdir()))
        self.assertEqual({'cover.jpg', 'Authority.flac', 'Chaos Control.flac'}, {p.name for p in album.iterdir()})
        with Image.open(album / 'cover.jpg') as cover:
            self.assertEqual('JPEG', cover.format)
        for title, artist in (('Authority', 'Solo'), ('Chaos Control', 'Group')):
            tags = File(album / (title + '.flac'), easy=True)
            self.assertEqual(['Various Artists'], tags['albumartist'])
            self.assertEqual([artist], tags['artist'])
        self.assertEqual(sources, {p: checksum(p) for p in folder.rglob('*') if p.is_file()})
        (album / 'my-notes.txt').write_text('keep')
        for mode in devices.VERIFICATION:
            self.assertFalse(self.sync(replace(self.options, verification=mode)).done)
        self.assertEqual('keep', (album / 'my-notes.txt').read_text())

    def test_homonyms_editions_and_repeated_song_titles_keep_their_own_files(self):
        for band, edition in (('Band', 'standard'), ('Band', 'deluxe'), ('Solo', 'original')):
            folder = self.library / edition
            for disc in (1, 2):
                make_audio(folder / f'{disc}.flac', album='Greatest Hits', artist=band,
                           musicbrainz_albumid=edition, title='Overture', discnumber=f'{disc}/2', tracknumber=1)
            (folder / 'cover.png').write_bytes(make_cover()['data'])
        self.sync()
        folders = list(self.player.iterdir())
        self.assertEqual(3, len(folders))
        for folder in folders:
            self.assertEqual({'Overture (Disc 1).flac', 'Overture (Disc 2).flac', 'cover.jpg'},
                             {p.name for p in folder.iterdir()})
            self.assertEqual(1, len({File(f)['musicbrainz_albumid'][0] for f in folder.glob('*.flac')}))
        self.assertFalse(self.sync().done)

    def test_switching_layout_moves_a_verified_cover_together_with_its_album(self):
        make_audio(self.library / 'one.flac', artist='Solo', album='First', title='Song', tracknumber=1)
        (self.library / 'cover.png').write_bytes(make_cover()['data'])
        self.sync(replace(self.options, folders=('Album artist', 'Album')))
        result = self.sync()
        self.assertEqual(0, result.written)
        self.assertEqual(2, len(result.done))
        self.assertEqual({'First'}, {p.name for p in self.player.iterdir()})
        self.assertEqual({'Song.flac', 'cover.jpg'}, {p.name for p in (self.player / 'First').iterdir()})
        self.assertFalse(self.sync().done)

    def test_user_artwork_is_not_moved_even_if_it_matches(self):
        make_audio(self.library / 'one.flac', artist='Solo', album='First', title='Song', tracknumber=1)
        (self.library / 'cover.png').write_bytes(make_cover()['data'])
        original = self.player / 'Solo/First/cover.jpg'
        original.parent.mkdir(parents=True)
        from sync.music import convert_image
        original.write_bytes(convert_image(make_cover()['data'], 'JPEG', 0)[0])
        self.sync(replace(self.options, folders=('Album artist', 'Album')))
        self.sync()
        self.assertEqual(original.read_bytes(), (self.player / 'First/cover.jpg').read_bytes())

    def test_formatting_only_touches_whole_credits_on_device_copies(self):
        for index, artist in enumerate(('VARIOUS ARTISTS', 'Various Artists feat. Guest'), 1):
            path = self.library / f'{index}.mp3'
            make_audio(path, album='Comp', title=f'Title {index}', artist=artist,
                       albumartist='various  artists', tracknumber=index)
        before = {p: checksum(p) for p in self.library.glob('*.mp3')}
        self.sync()
        for index, artist in enumerate(('Various Artists', 'Various Artists feat. Guest'), 1):
            copy = self.player / f'Comp/Title {index}.mp3'
            self.assertEqual([artist], File(copy, easy=True)['artist'])
            self.assertEqual(['Various Artists'], File(copy, easy=True)['albumartist'])
            self.assertTrue(identical_encoded_audio(self.library / f'{index}.mp3', copy))
        self.assertEqual(before, {p: checksum(p) for p in self.library.glob('*.mp3')})

    def test_profile_and_read_only_preview_use_the_same_settings(self):
        make_audio(self.library / 'music.flac', artist='Band', album='Live', title='Song', tracknumber=1)
        data = devices.preferences()
        devices.remember(data, 'Player', devices.identify(self.player), self.options)
        saved = devices.profile_options(data, 'Player')
        for key, value in devices.MUSIC_AND_COVER.items():
            self.assertEqual(value, getattr(saved, key))
        with patch.object(cli, 'show') as show:
            cli.dry_run(mixie, [str(self.player), '--music-and-cover', '--verification', 'deep'])
        plan, selection = show.call_args.args
        self.assertEqual('Deep', plan.options.verification)
        self.assertEqual(['Live/Song.flac'], [plan.actions[i].target for i in selection])
        self.assertFalse(list(self.player.iterdir()))


class CompilationIngest(StagedFixture):
    def test_offline_staging_and_verified_output_use_one_credit(self):
        titles = ['Opening', 'Finale']
        self.release('edition', 'Collection', 'VARIOUS ARTISTS', titles)
        for i, title in enumerate(titles, 1):
            self.song('Download', f'{i}.flac', 'Collection', 'VARIOUS ARTISTS', title,
                      f'edition-{i}', str(i) + '/2')
        sort.stage_for_ingest(organize=True)
        self.assertEqual(['Various Artists - Collection'], [p.name for p in self.staged_albums()])
        self.ingest()
        tracks = list((self.library / 'Various Artists').rglob('*.flac'))
        self.assertEqual(2, len(tracks), self.log.getvalue()[-2000:])
        for path in tracks:
            for field in ('albumartist', 'artist'):
                self.assertEqual(['Various Artists'], File(path)[field])
        self.assertFalse(mixie.load_review_queue())
