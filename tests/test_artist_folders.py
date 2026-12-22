"""File artist aliases without changing credits or losing old archive proof."""
import shutil
from unittest.mock import patch

from mutagen import File
from backups import artist_folders as moves, library as backup, retirement
from backups.coverage import Coverage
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
from support import make_audio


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

    def numbered_zip(self, folder, edit=None):
        prior = self.new/folder.name
        shutil.copytree(folder, prior)
        for i, track in enumerate(sorted(prior.rglob('*.flac')), 1):
            track.rename(track.with_name(f'{i:02d} - {track.name}'))
        if edit:
            edit(prior)
        moves._publish(self.backup, prior, sort.file_manifest(prior))
        shutil.rmtree(self.new)
        return self.backup/'Library'/self.new.name/(folder.name+'.zip')

    def test_numbered_destination_is_a_separate_backup_not_a_conflicting_live_album(self):
        self.old.mkdir()
        self.ingest_artist('VARIOUS ARTISTS')
        folder = self.old/'Collection'
        files = sort.file_manifest(folder)
        state = final._state()
        target_zip = self.numbered_zip(folder)
        source_zip = self.backup/'Library'/self.old.name/target_zip.name
        original, numbered = source_zip.read_bytes(), target_zip.read_bytes()
        before = sort.file_manifest(self.backup)
        rt.cli(['--artist-folders'])
        self.assertIn('Verified 2 renamed tracks', self.log.getvalue())
        self.assertEqual(before, sort.file_manifest(self.backup))
        self.assertFalse(self.new.exists())
        rt.cli(['--artist-folders','--apply'])
        self.assertEqual(files, sort.file_manifest(self.new/folder.name))
        self.assertFalse(self.old.exists())
        self.assertEqual({original, numbered}, {p.read_bytes() for p in (self.backup/backup.RETAINED).rglob('*.zip')})
        self.assertEqual(files, {n:h for n,h in backup.inspect_zip(target_zip)[0].items() if n != backup.MANIFEST})
        self.assertEqual(1, report.quick_check()['unchanged'])
        self.assertEqual(state, final._state())
        row, = state['finalized'].values()
        final._validate_archives(row)
        self.assertEqual(2, layout.audit(self.backup, deep=True)['retained_zips'])
        hashes = sort.file_manifest(self.library)
        retirement._old_albums(self.backup, backup.groups(self.library, hashes), '',
                               Coverage(self.library, hashes), lambda *args: self.fail('History must stay pinned'))
        after = sort.file_manifest(self.backup)
        rt.cli(['--artist-folders','--apply'])
        self.assertEqual(after, sort.file_manifest(self.backup))

    def test_changed_tags_and_track_prefixes_require_identical_encoded_audio(self):
        folder = self.old/'Partial (Incomplete, 2 of 9)'
        make_audio(folder/'song.flac', title='Current title')
        def retag(prior):
            track = File(prior/'01 - song.flac')
            track['title'] = ['Previous title']
            track.save()
        target_zip = self.numbered_zip(folder, retag)
        archived = target_zip.read_bytes()
        live = sort.file_manifest(folder)
        rt.cli(['--artist-folders','--apply'])
        self.assertIn('1 identical audio stream', self.log.getvalue())
        self.assertEqual(live, sort.file_manifest(self.new/folder.name))
        retained, = (self.backup/backup.RETAINED/self.new.name).glob('*.zip')
        self.assertEqual(archived, retained.read_bytes())

    def test_different_recording_blocks_even_with_the_expected_name_and_duration(self):
        folder = self.old/'Title'
        make_audio(folder/'song.flac', title='Song')
        def change_recording(prior):
            track = prior/'01 - song.flac'
            data = bytearray(track.read_bytes())
            data[-1] ^= 1
            track.write_bytes(data)
        archive = self.numbered_zip(folder, change_recording)
        before = sort.file_manifest(self.library), sort.file_manifest(self.backup)
        with self.assertRaisesRegex(ValueError, 'Backup differs') as caught:
            rt.cli(['--artist-folders','--apply'])
        for detail in (str(archive), '01 - song.flac', 'Only in folder', 'Only in ZIP'):
            self.assertIn(detail, str(caught.exception))
        self.assertEqual(before, (sort.file_manifest(self.library), sort.file_manifest(self.backup)))
        self.assertFalse(list(moves.records()))

    def test_one_recording_cannot_cover_two_and_changed_artwork_still_blocks(self):
        folder = self.album(self.old)
        (folder/'other.flac').write_bytes(b'other')
        def repeat(prior):
            (prior/'01 - other.flac').write_bytes(b'original')
        archive = self.numbered_zip(folder, repeat)
        with self.assertRaisesRegex(ValueError, 'Backup differs'):
            rt.cli(['--artist-folders','--apply'])
        archive.unlink()
        self.numbered_zip(folder, lambda p: (p/'cover.jpg').write_bytes(b'different'))
        with self.assertRaisesRegex(ValueError, 'Changed .*cover.jpg'):
            rt.cli(['--artist-folders','--apply'])
        self.assertTrue(folder.exists())

    def test_resume_after_protecting_numbered_zip_verifies_history_again(self):
        folder = self.album(self.old)
        files = sort.file_manifest(folder)
        moves._publish(self.backup, folder, files)
        archive = self.numbered_zip(folder)
        earlier = archive.read_bytes()
        with patch.object(backup,'publish',side_effect=OSError('full disk')):
            with self.assertRaisesRegex(OSError, 'full disk'):
                rt.cli(['--artist-folders','--apply'])
        retained, = (self.backup/backup.RETAINED/self.new.name).glob('*.zip')
        self.assertEqual(earlier, retained.read_bytes())
        self.assertFalse(archive.exists())
        retained.write_bytes(earlier + b'changed')
        with self.assertRaisesRegex(RuntimeError, 'retained destination ZIP'):
            rt.cli(['--artist-folders','--apply'])
        retained.write_bytes(earlier)
        rt.cli(['--artist-folders','--apply'])
        self.assertEqual(files, sort.file_manifest(self.new/folder.name))
        self.assertEqual(earlier, retained.read_bytes())
        backup.inspect_zip(archive)
        self.assertFalse(self.old.exists())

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

    def test_merge_existing_alias_preview_apply_and_reimport_preserves_old_receipts(self):
        source, kept = self.library/'SAMURAI (Refused)', self.library/'SAMURAI'
        self.ingest_artist(source.name)
        kept.mkdir()
        before = sort.file_manifest(source)
        original = final._state()
        args = ['--artist-alias', source.name, kept.name]
        with self.assertRaisesRegex(ValueError, '--merge'):
            rt.cli(args + ['--apply'])
        self.assertEqual(0, rt.cli(['--artist-folders', '--group', kept.name]))
        saved = sort.file_manifest(self.backup)
        args.append('--merge')
        self.assertEqual(0, rt.cli(args))
        self.assertEqual(saved, sort.file_manifest(self.backup))
        self.assertEqual(before, sort.file_manifest(source))
        self.assertFalse(folders.preferences(self.library))
        self.assertFalse(list(moves.records()))
        self.assertEqual(0, rt.cli(args + ['--apply']))
        self.assertFalse(source.exists())
        self.assertEqual(before, sort.file_manifest(kept))
        self.assertEqual(kept, folders.choose(self.library, 'SAMURAI (refused)'))
        self.assertEqual(self.library/'Refused', folders.choose(self.library, 'Refused'))
        self.assertEqual(original, final._state())
        for row in original['finalized'].values():
            final._validate_archives(row)
        self.assertEqual(1, report.quick_check()['unchanged'])
        for track in kept.rglob('*.flac'):
            self.assertEqual([source.name], File(track)['artist'])
        self.assertTrue((self.backup/'Library'/kept.name/'Collection.zip').is_file())
        self.assertEqual(1, len(list((self.backup/backup.RETAINED/source.name).glob('*.zip'))))
        saved = sort.file_manifest(self.backup)
        self.assertEqual(0, rt.cli(args + ['--apply']))
        self.assertEqual(saved, sort.file_manifest(self.backup))
        self.release('another', 'Another', source.name, ['New song', 'Ending'])
        for i, title in enumerate(['New song', 'Ending'], 1):
            self.song('New', f'new-{i}.flac', 'Another', source.name, title, f'another-{i}', str(i) + '/2')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue()[-1200:])
        self.assertTrue((kept/'Another').is_dir())
        self.assertFalse(source.exists())
        self.assertEqual(2, report.quick_check()['unchanged'])

    def test_merge_scopes_changes_to_the_requested_pair_and_keeps_equal_files_once(self):
        for name in ('Alias', 'Keeper', 'Refused', 'Unrelated feat. Guest'):
            self.album(self.library/name)
        self.album(self.library/'Alias', 'Move')
        self.album(self.library/'Keeper', 'Stay')
        folders.group_settings(self.library, ['Keeper'], apply=True)
        self.assertEqual(0, rt.cli(['--artist-alias', 'alias', 'Keeper', '--merge', '--apply']))
        self.assertEqual({'Move','Stay','Title'}, {p.name for p in (self.library/'Keeper').iterdir()})
        self.assertEqual(3, len(list((self.library/'Keeper').rglob('*.flac'))))
        self.assertEqual({'Keeper','Refused','Unrelated feat. Guest'}, {p.name for p in self.library.iterdir()})
        self.assertEqual(['Keeper'], folders.group_settings(self.library))
        self.assertEqual({'alias':'Keeper'}, folders.preferences(self.library))
        identity = {'name':'Refused', 'credit':'Alias', 'id':'catalog-id'}
        self.assertEqual(self.library/'Keeper', folders.choose(self.library,'Alias',identity=identity))
        self.assertEqual(self.library/'Refused', folders.choose(self.library,'Refused'))

    def test_alias_merge_conflict_never_moves_an_earlier_album_or_saves_a_link(self):
        self.album(self.library/'Alias', 'Earlier')
        self.album(self.library/'Alias', 'Same title', b'first')
        self.album(self.library/'Keeper', 'Same title', b'other edition')
        before = sort.file_manifest(self.library)
        for flags in ([], ['--apply']):
            with self.assertRaisesRegex(ValueError, 'Conflicting editions'):
                rt.cli(['--artist-alias','Alias','Keeper','--merge',*flags])
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertFalse(folders.preferences(self.library))
        self.assertFalse(list(self.backup.rglob('*.zip')))
        self.assertFalse(list(moves.records()))

    def test_alias_merge_resumes_after_move_and_rechecks_the_destination_before_linking(self):
        self.album(self.library/'Source')
        kept = self.library/'Keeper'
        kept.mkdir()
        args = ['--artist-alias', 'Source', 'Keeper', '--merge', '--apply']
        with patch.object(folders, 'link', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            rt.cli(args)
        self.assertFalse((self.library/'Source').exists())
        self.assertFalse(folders.preferences(self.library))
        with self.assertRaisesRegex(RuntimeError, '--artist-alias'):
            rt.cli(['--artist-folders','--apply'])
        (self.library/'Elsewhere').mkdir()
        with self.assertRaisesRegex(RuntimeError, '--artist-alias'):
            rt.cli(['--artist-alias','Source','Elsewhere','--merge','--apply'])
        song = kept/'Title/song.flac'
        payload = song.read_bytes()
        song.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'Album changed'):
            rt.cli(args)
        self.assertFalse(folders.preferences(self.library))
        song.write_bytes(payload)
        rt.cli(args)
        moves.require_ready()
        self.assertEqual(kept, folders.choose(self.library, 'Source'))

    def test_alias_merge_rejects_ambiguous_unsafe_and_missing_folders(self):
        self.album(self.library/'Source')
        (self.library/'Keeper').mkdir()
        (self.library/'SOURCE').mkdir()
        (self.library/'Link').symlink_to(self.library/'Source', target_is_directory=True)
        for a,b in [('Source','Keeper'),('Keeper','keeper'),('Link','Keeper'),
                    ('../Other','Keeper'),('Keeper','Missing'),('Missing','Keeper'),
                    ('Various Artists','Keeper'),('Keeper','Various Artists')]:
            with self.subTest(source=a, destination=b), self.assertRaises(ValueError):
                rt.cli(['--artist-alias',a,b,'--merge','--apply'])
        self.assertFalse(folders.preferences(self.library))
        self.assertFalse(list(moves.records()))

    def test_features_file_with_lead_without_splitting_band_names_or_compilations(self):
        lead = self.library/'Lead'
        lead.mkdir()
        for label in ('LEAD feat. Guest', 'Lead FEAT Guest', 'lead ft. A & B',
                      'Lead (featuring Guest)', 'Lead [Ft. Guest]', 'Lead feat. A feat. B'):
            self.assertEqual(lead, sort.filing_directory(self.library, label), label)
        for name in ('Earth, Wind & Fire', 'Simon & Garfunkel', 'Jill and Jack', 'Duo x Duo',
                     'Feature', 'Various Artists feat. Band', 'The Features'):
            self.assertEqual(self.library/name, folders.choose(self.library, name))
        self.assertEqual(lead/'Song feat. Guest', sort.filing_directory(lead, 'Song feat. Guest'))
        self.assertEqual(self.library/'Earth, Wind & Fire', folders.choose(self.library, 'Earth, Wind & Fire feat. Guest'))

    def test_group_thirty_credits_offline_and_remember_only_whole_artist_names(self):
        credits = ['mobiius', 'mobiius & Auxthentic', 'Circuit Preacher x mobiius',
                   'Kerala, mobiius, Taylor Tuke', 'Lucille Croft, mobiius', 'mobiius and Auxthentic',
                   'mobiius, Urbanstep, PR1ME', 'Guest × MOBIIUS', 'mobiius feat. Band',
                   'Other (featuring mobiius)'] + [f'mobiius x Guest {i}' for i in range(20)]
        for i, name in enumerate(credits):
            self.album(self.library/name, f'Song {i} (Single)', f'track {i}'.encode())
        other = self.album(self.library/'Notmobiius x Musician')
        unrelated = self.album(self.library/'Lead feat. Guest')
        args = ['--artist-folders', '--group', 'Mobiius', 'Conquer Divide', 'Halestorm']
        before = sort.file_manifest(self.library)
        self.assertEqual(0, rt.cli(args))
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertEqual([], folders.group_settings(self.library))
        self.assertFalse(list(self.backup.rglob('*.zip')))
        with patch.object(mixie, 'preview_album', side_effect=AssertionError('unnecessary rescan')):
            self.assertEqual(0, rt.cli(args + ['--apply']))
        target = self.library/'Mobiius'
        self.assertEqual(30, len(list(target.iterdir())))
        for i, name in enumerate(credits):
            folder = f'Song {i} (Single)'
            self.assertFalse((self.library/name).exists())
            self.assertEqual(f'track {i}'.encode(), (target/folder/'song.flac').read_bytes())
            self.assertEqual(target/folder, moves.live_folder(self.library/name/folder))
            moves._checked(self.backup/'Library/Mobiius'/(folder+'.zip'), sort.file_manifest(target/folder))
        self.assertTrue(other.exists() and unrelated.exists())
        for name in ('mobiius + New Artist', 'Another x mobiius', 'A, MOBIIUS & B', 'mobiius with Someone'):
            self.assertEqual(target, folders.choose(self.library, name))
        for name in ('Mobiius II', 'NotMobiius', 'Other feat. Mobiius II', 'A & B', 'Mobiius Project, B'):
            self.assertNotEqual(target, folders.choose(self.library, name))
        self.assertEqual(self.library/'Conquer Divide', folders.choose(self.library, 'Conquer Divide & Guest'))
        self.assertEqual(self.library/'Halestorm', folders.choose(self.library, 'Guest x Halestorm'))
        self.assertEqual(self.inbox/'Guest x Halestorm', folders.choose(self.inbox, 'Guest x Halestorm'))
        self.assertEqual(0, rt.cli(args + ['--apply']))
        self.assertEqual(30, len(list((self.backup/backup.RETAINED).rglob('*.zip'))))

    def test_verified_collaboration_move_preserves_tags_history_and_quick_check(self):
        self.ingest_artist('Guest x Lead')
        original = self.library/'Guest x Lead'
        before = sort.file_manifest(original)
        receipts = final._state()
        self.assertEqual(0, rt.cli(['--artist-folders','--group','Lead','--apply']))
        self.assertEqual(before, sort.file_manifest(self.library/'Lead'))
        self.assertEqual(receipts, final._state())
        self.assertFalse(original.exists())
        for row in receipts['finalized'].values():
            final._validate_archives(row)
            self.assertTrue(final.is_album_finalized(mixie, row, expected_fingerprint=row['fingerprint']))
        self.assertEqual(1, report.quick_check()['unchanged'])
        layout.audit(final._root(), deep=True)
        for track in (self.library/'Lead').rglob('*.flac'):
            self.assertEqual(['Guest x Lead'], File(track)['artist'])
            self.assertEqual(['Guest x Lead'], File(track)['albumartist'])

    def test_competing_collaborations_block_before_first_move_and_never_save_preference(self):
        self.album(self.library/'Artist and Alpha', payload=b'first')
        self.album(self.library/'Artist & Beta', payload=b'second')
        before = sort.file_manifest(self.library)
        for flags in ([], ['--apply']):
            with self.assertRaisesRegex(ValueError, 'Conflicting albums'):
                rt.cli(['--artist-folders','--group','Artist',*flags])
            self.assertEqual(before, sort.file_manifest(self.library))
            self.assertFalse(list(self.backup.rglob('*.zip')))
            self.assertEqual([], folders.group_settings(self.library))

    def test_two_missing_lead_folders_do_not_create_case_variants_or_duplicate_albums(self):
        for artist in ('Band feat. One', 'band ft. Two'):
            self.album(self.library/artist)
        self.assertEqual(0, rt.cli(['--artist-folders','--apply']))
        self.assertEqual(['Band'], [p.name for p in self.library.iterdir()])
        self.assertEqual(1, len(list(self.library.rglob('*.flac'))))
        self.assertEqual(1, len(list((self.backup/'Library').rglob('*.zip'))))
        self.assertEqual(2, len(list((self.backup/backup.RETAINED).rglob('*.zip'))))

    def test_alias_and_group_preferences_survive_each_other(self):
        kept = self.library/'Stage Name'
        kept.mkdir()
        folders.link('Another Name', kept.name, apply=True)
        rt.cli(['--artist-folders','--group','Lead','--apply'])
        folders.link('Third Name', kept.name, apply=True)
        self.assertEqual(kept, folders.choose(self.library, 'Another Name'))
        self.assertEqual(kept, folders.choose(self.library, 'Third Name'))
        self.assertEqual(self.library/'Lead', folders.choose(self.library, 'Guest & Lead'))
        self.assertEqual(self.library/'Lead', folders.choose(self.library, 'Guest', single_credit='Guest feat. Lead'))
        self.assertEqual(self.new, folders.choose(self.library, 'Various Artists', single_credit='Guest feat. Lead'))

    def test_older_feature_move_then_new_casing_keeps_import_proof(self):
        with patch.object(folders, 'credit_owner', side_effect=lambda name, groups=(): name):
            self.ingest_artist('lead feat. Guest')
        self.assertTrue((self.library/'lead feat. Guest').is_dir())
        rt.cli(['--artist-folders', '--apply'])
        self.assertTrue((self.library/'lead').is_dir())
        rt.cli(['--artist-folders', '--group', 'Lead', '--apply'])
        row, = final._state()['finalized'].values()
        final._validate_archives(row)
        self.assertEqual(self.library/'Lead/Collection', moves.live_folder(self.library/'lead feat. Guest/Collection'))
        self.assertEqual(1, report.quick_check()['unchanged'])

    def test_interrupted_grouping_recovers_without_rescanning_or_losing_credits(self):
        for artist in ('Main x A', 'Main & B'):
            self.album(self.library/artist, artist)
        publish = moves._publish
        def stop(root, folder, files):
            if folder.parent.name == 'Main':
                raise OSError('interrupted publication')
            return publish(root, folder, files)
        args = ['--artist-folders', '--group', 'Main', '--apply']
        with patch.object(moves, '_publish', side_effect=stop), self.assertRaisesRegex(OSError, 'interrupted'):
            rt.cli(args)
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            moves.require_ready()
        self.assertEqual(0, rt.cli(args))
        moves.require_ready()
        self.assertEqual({'Main & B', 'Main x A'}, {p.name for p in (self.library/'Main').iterdir()})
        self.assertEqual(2, len(list((self.backup/'Library/Main').glob('*.zip'))))

    def test_unsafe_group_requests_do_not_move_music(self):
        self.album(self.library/'Lead ft. Guest')
        for args in ([], ['../Lead'], ['Various Artists'], ['Lead feat. Other'], ['Lead', 'LEAD'], ['--typo']):
            with self.assertRaises(ValueError):
                rt.cli(['--artist-folders', '--group', *args, '--apply'])
        self.assertTrue((self.library/'Lead ft. Guest').exists())
        self.assertEqual([], folders.group_settings(self.library))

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
