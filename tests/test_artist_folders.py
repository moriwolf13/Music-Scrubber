"""File artist aliases without changing credits or losing old archive proof."""
import shutil
from unittest.mock import patch

from mutagen import File
from backups import artist_folders as moves, library as backup
from ingest import artist_folders as folders
import lookup
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_full_retest as full
import mixie_retest as rt
import mixie_retest_report as report
import mixie_versions as versions
import sort
import tag
from test_staged_completion import StagedFixture


class ArtistFolders(StagedFixture):
    def setUp(self):
        super().setUp()
        self.old = self.library/'VARIOUS ARTISTS'
        self.new = self.library/'Various Artists'
        for key, path in {'ROOT': self.script, 'BACKUP': self.backup,
                          'MARKER': self.script/'marker', 'SESSIONS': self.script/'sessions'}.items():
            self.stack.enter_context(patch.object(rt, key, path))

    def album(self, parent, name='Title', payload=b'original'):
        album = parent/name
        album.mkdir(parents=True)
        (album/'song.flac').write_bytes(payload)
        (album/'cover.jpg').write_bytes(self.cover['data'])
        return album

    def ingest_artist(self, artist):
        titles = ['Opening', 'Finale']
        self.release('edition', 'Collection', artist, titles)
        for i, title in enumerate(titles, 1):
            self.song('Download', f'{i}.flac', 'Collection', artist, title, f'edition-{i}', str(i) + '/2')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue()[-1600:])

    def test_compilation_repair_preserves_actual_import_and_archive_receipts(self):
        self.old.mkdir()
        self.ingest_artist('VARIOUS ARTISTS')
        before = sort.file_manifest(self.old)
        self.assertEqual(len(list(self.old.rglob('*.flac'))), 2)
        state = final._state()
        saved = sort.file_manifest(self.backup)
        self.assertEqual(0, rt.cli(['--artist-folders']))
        self.assertEqual(before, sort.file_manifest(self.old))
        self.assertFalse(self.new.exists())
        self.assertEqual(saved, sort.file_manifest(self.backup))
        self.assertEqual(0, rt.cli(['--artist-folders', '--apply']))
        self.assertFalse(self.old.exists())
        self.assertEqual(before, sort.file_manifest(self.new))
        self.assertEqual(self.new, sort.filing_directory(self.library, 'VARIOUS ARTISTS'))
        prior, = (self.backup/backup.RETAINED/'VARIOUS ARTISTS').glob('*.zip')
        backup.inspect_zip(prior, retained=True)
        current = self.backup/'Library/Various Artists/Collection.zip'
        backup.inspect_zip(current)
        self.assertEqual(state, final._state())
        row, = state['finalized'].values()
        final._validate_archives(row)
        issue = dict(import_name=row['import_name'], tracks=row['tracks'])
        self.assertTrue(final.is_album_finalized(mixie, issue, expected_fingerprint=row['fingerprint']))
        for batch in state['completed'].values():
            for receipt in batch.get('albums') or [batch]:
                final._validate_archives(receipt)
        check = report.quick_check()
        self.assertEqual(check['unchanged'], 1, check)
        self.assertEqual(check['missing'], [])
        layout.audit(final._root(), deep=True)
        after = sort.file_manifest(self.backup)
        self.assertEqual(0, rt.cli(['--artist-folders', '--apply']))
        self.assertEqual(after, sort.file_manifest(self.backup))
        current.unlink()
        with self.assertRaises((OSError, ValueError, RuntimeError)):
            final._validate_archives(row)

    def test_counted_albums_survive_interrupted_publish_and_resume(self):
        names = ['Radio (Incomplete, 3 of unknown)', 'Score (Incomplete, 23 of 34)']
        for name in names:
            album = self.album(self.old, name)
            moves._publish(self.backup, album, sort.file_manifest(album))
        before = sort.file_manifest(self.old)
        with patch.object(backup, 'publish', side_effect=OSError('full disk')):
            with self.assertRaisesRegex(OSError, 'full disk'):
                rt.cli(['--artist-folders', '--apply'])
        self.assertTrue((self.new/names[0]).is_dir())
        self.assertTrue((self.old/names[1]).is_dir())
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            final.live_path(self.old/names[0])
        with self.assertRaisesRegex(RuntimeError, 'interrupted'), mixie.ingest_session():
            self.fail('Interrupted artist moves must be resolved first')
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            full.prepare()
        rt.cli(['--artist-folders', '--apply'])
        self.assertEqual(before, sort.file_manifest(self.new))
        for name in names:
            self.assertEqual(final.live_path(self.old/name/'song.flac'), self.new/name/'song.flac')
            backup.inspect_zip(self.backup/'Library'/self.new.name/(name+'.zip'))

    def test_conflicting_editions_block_before_any_music_or_backup_changes(self):
        self.album(self.old, 'First')
        self.album(self.old, 'Second')
        self.album(self.new, 'Second', b'different')
        before = sort.file_manifest(self.library), sort.file_manifest(self.backup)
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            rt.cli(['--artist-folders','--apply'])
        self.assertEqual(before, (sort.file_manifest(self.library), sort.file_manifest(self.backup)))

    def test_only_byte_identical_album_with_art_can_be_consolidated(self):
        source = self.album(self.old)
        target = self.new/source.name
        shutil.copytree(source, target)
        hashes = sort.file_manifest(source)
        (target/'cover.jpg').write_bytes(b'other art')
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            rt.cli(['--artist-folders','--apply'])
        shutil.copy2(source/'cover.jpg', target/'cover.jpg')
        rt.cli(['--artist-folders','--apply'])
        self.assertEqual(hashes, sort.file_manifest(target))
        self.assertFalse(source.exists())
        self.assertEqual(1, len(list((self.backup/backup.RETAINED).rglob('*.zip'))))

    def test_symlinks_and_active_recovery_are_rejected(self):
        self.album(self.old)
        self.new.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            rt.cli(['--artist-folders','--apply'])
        self.new.unlink()
        rt.MARKER.touch()
        with self.assertRaisesRegex(RuntimeError, 'retest'):
            rt.cli(['--artist-folders','--apply'])
        self.assertTrue(self.old.is_dir())

    def test_space_and_zip_failures_stop_before_the_first_move(self):
        album = self.album(self.old)
        files = sort.file_manifest(album)
        with patch.object(backup, 'require_space', side_effect=RuntimeError('insufficient space')):
            with self.assertRaisesRegex(RuntimeError, 'insufficient space'):
                rt.cli(['--artist-folders', '--apply'])
        moves._publish(self.backup, album, files)
        (album/'song.flac').write_bytes(b'changed after backup')
        with self.assertRaisesRegex(ValueError, 'Backup differs'):
            rt.cli(['--artist-folders', '--apply'])
        self.assertEqual(b'changed after backup', (album/'song.flac').read_bytes())
        self.assertFalse(self.new.exists())
        self.assertFalse(list(moves.records()))

    def test_competing_artist_spellings_never_guess_which_to_keep(self):
        self.album(self.old)
        self.album(self.library/'Various ARTISTS', 'Other')
        before = sort.file_manifest(self.library)
        with self.assertRaisesRegex(ValueError, 'alternative artist'):
            rt.cli(['--artist-folders','--apply'])
        with self.assertRaisesRegex(ValueError, 'Multiple library folders'):
            folders.choose(self.library, 'Various Artists')
        self.assertEqual(before, sort.file_manifest(self.library))

    def test_explicit_folder_preference_follows_import_but_never_rewrites_credits(self):
        kept = self.library/'Earlier Name'
        kept.mkdir()
        args = ['--artist-alias', 'New Name', kept.name]
        rt.cli(args)
        self.assertEqual(self.library/'New Name', sort.filing_directory(self.library, 'New Name'))
        rt.cli(args + ['--apply'])
        self.assertEqual(kept, sort.filing_directory(self.library, 'NEW NAME'))
        self.assertEqual({}, folders.preferences(self.inbox))
        self.ingest_artist('New Name')
        self.assertFalse((self.library/'New Name').exists())
        tracks = list(kept.rglob('*.flac'))
        self.assertEqual(2, len(tracks))
        for path in tracks:
            for field in ('albumartist','artist'):
                self.assertEqual(File(path)[field], ['New Name'])
        self.assertEqual(report.quick_check()['unchanged'], 1)
        for source in ('../bad', 'Various Artists', kept.name):
            with self.assertRaises(ValueError):
                folders.link(source, kept.name, apply=True)
        (self.library/'New Name').mkdir()
        with self.assertRaises(ValueError):
            folders.choose(self.library,'New Name')

    def test_artist_spelling_is_distinct_from_album_title_and_unrelated_accents(self):
        kept = self.library/'Mötley Crüe'
        kept.mkdir()
        self.assertEqual(kept, folders.choose(self.library,'Motley Crue'))
        self.assertEqual(kept/'VARIOUS ARTISTS',sort.filing_directory(kept, 'VARIOUS ARTISTS'))
        (self.library/'Björk').mkdir()
        self.assertEqual(self.library/'Bjork', folders.choose(self.library,'Bjork'))
        self.assertEqual(self.new, folders.choose(self.library, 'VARIOUS ARTISTS'))
        self.assertEqual(self.library/'VARIOUS ARTISTS feat. Band',folders.choose(self.library, 'VARIOUS ARTISTS feat. Band'))

    def test_artist_id_requires_verified_owner_and_unambiguous_identifier(self):
        artist = dict(id='a8251923-178b-4ea4-99cd-c7fd00c4ff56', name='Stage Name')
        identity = versions.release_artist({'artist-credit':[{'artist':artist}]})
        self.assertEqual(identity['id'],artist['id'])
        for entries in ([{'artist':artist}, {'artist':artist}], [{'artist':dict(artist, name='VARIOUS ARTISTS')}],
                        [{'artist':dict(artist, id='bad')}], [{'artist':artist, 'joinphrase':' feat. ' }]):
            self.assertIsNone(versions.release_artist({'artist-credit':entries}))
        previous = self.library/'Earlier Artist'
        track = self.album(previous)/'song.flac'
        digest = sort.file_checksum(track).hex()
        def entry(mbid):
            return dict(evidence=dict(folder_identity=dict(id=mbid)),receipt={str(track):digest},
                        input_map={'song':dict(destination=str(track),destination_sha256=digest)})
        def choose(*ids):
            return folders.choose(self.library,'Stage Name',identity=identity,entries=[entry(m) for m in ids])
        self.assertEqual(previous, choose(identity['id']))
        with self.assertRaisesRegex(ValueError,'Different MusicBrainz'):
            choose(identity['id'],'b8251923-178b-4ea4-99cd-c7fd00c4ff56')
        track.write_bytes(b'other artist')
        self.assertEqual(self.library/'Stage Name', choose(identity['id']))
        metadata = dict(album_artist='Stage Name',folder_identity=identity)
        with patch.object(lookup,'get_release_metadata',side_effect=[metadata,dict(album_artist='Stage Name')]):
            self.assertNotIn('folder_identity',lookup.common_release_metadata(['one','two']))

    def test_two_separate_imports_with_the_same_provider_artist_keep_one_folder(self):
        mbid = 'a8251923-178b-4ea4-99cd-c7fd00c4ff56'
        for rid, artist in [('first','Old Name'), ('second','New Name')]:
            titles = [rid + ' Intro', rid + ' Finale']
            self.release(rid, rid, artist, titles)
            self.releases[rid]['artist-credit'] = [dict(artist=dict(id=mbid, name=artist), name=artist)]
            for n,title in enumerate(titles,1):
                self.song(rid, f'{rid}{n}.flac', rid, artist, title, f'{rid}-{n}', str(n) + '/2')
            self.ingest()
            self.assertFalse(mixie.load_review_queue(), self.log.getvalue()[-1400:])
        self.assertEqual([p.name for p in self.library.iterdir()], ['Old Name'])
        self.assertEqual(report.quick_check()['unchanged'],2)
        newer = list((self.library/'Old Name/second').rglob('*.flac'))
        self.assertEqual(len(newer), 2)
        self.assertEqual(File(newer[0])['albumartist'],['New Name'])

    def test_real_retest_provenance_preserves_the_chosen_folder_after_a_credit_change(self):
        self.ingest_artist('Earlier Credit')
        full.prepare()
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        manifest = mixie.completion_source_manifest(mixie._album_issue(album))
        self.assertEqual(folders.choose(self.library, 'Later Credit', manifest=manifest, album='Collection'),
                         self.library/'Earlier Credit')

    def test_retest_reuses_only_the_actual_album_and_transaction(self):
        parent = self.library/'Former Credit'
        track = self.album(parent)/'song.flac'
        digest = sort.file_checksum(track).hex()
        data = dict(library_only=True, album_inputs={'drop':'Former Credit/Title'},
                    hashes={'Former Credit/Title/song.flac':digest})
        plan = dict(kind='organized_album',tracks={'leaf':{}},origins={'leaf':'drop/song.flac'},
                    transactions={'drop':'txn'},payload_hashes={'leaf':digest})
        def choose():
            return folders.choose(self.library,'New Credit',manifest={'provenance':plan}, album='Title')
        with patch.object(full,'current',return_value='session'), patch.object(report,'details',return_value=data), \
                patch.object(full,'session_path',return_value=self.script), \
                patch.object(rt,'_json',return_value={'drop':dict(name='drop',transaction='txn')}):
            self.assertEqual(parent, choose())
            plan['transactions']['drop'] = 'other'
            self.assertEqual(self.library/'New Credit', choose())
            plan['transactions']['drop'] = 'txn'
            track.write_bytes(b'now different')
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                choose()
