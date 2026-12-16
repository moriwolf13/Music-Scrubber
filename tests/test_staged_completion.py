"""Ingest and restart with intact staging and a deliberately empty Inbox."""
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

from mutagen import File
import archive
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import sort
import tag
import test_offline_staging as staging_tests
from test_final_metadata_stabilization import _ProviderCase


class StagedFixture(_ProviderCase):
    release = staging_tests.StagingIngest.release
    named = staging_tests.StagingIngest.named
    song = staging_tests.StagingIngest.song
    identify = staging_tests.StagingIngest.identify
    ingest = staging_tests.StagingIngest.ingest

    def setUp(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from support import make_cover
        super().setUp()
        self.names, self.alternatives = {}, {}
        self.log = StringIO()
        self.cover = make_cover()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ, {'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        staging_tests.enable_clean_layout(self)

    def stage_inputs(self, *names):
        for index, name in enumerate(names):
            rid = f'edition-{index}'
            titles = [name+' opener', name+' closer']
            self.release(rid,name,'Band',titles)
            for i,title in enumerate(titles,1):
                self.song('Download '+name, f'{name}-{i}.flac',name,'Band',title,f'{rid}-{i}',str(i)+'/2')
        sort.stage_for_ingest(organize=True)
        for origin in self.inbox.iterdir():
            shutil.rmtree(origin)


class StagedCompletion(StagedFixture):
    def test_quick_check_requires_current_library_and_zip_and_never_starts_ingest(self):
        import audio
        import mixie_retest as rt
        import mixie_retest_report as report
        import mixie_native_worker as worker
        for key, path in {'ROOT': self.script, 'BACKUP': self.backup,
                          'MARKER': self.script/'marker', 'SESSIONS': self.script/'sessions'}.items():
            self.stack.enter_context(patch.object(rt, key, path))
        self.stage_inputs('One', 'Two')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        before = sort.file_manifest(self.library)
        backups = sort.file_manifest(self.backup)
        with patch.object(audio, 'inspect_audio', side_effect=AssertionError('decoded audio')), \
                patch.object(sort, 'zip_manifest', side_effect=AssertionError('unpacked ZIP')):
            check = worker.execute({'op':'retest_check'})
            self.assertEqual(check['unchanged'], 2, check)
            self.assertEqual(rt.cli(['--check-library']), 0)
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertEqual(backups, sort.file_manifest(self.backup))
        self.assertFalse(any(self.inbox.iterdir()))
        self.assertFalse(rt.SESSIONS.exists())
        path = next((self.library/'Band/One').rglob('*.flac'))
        path.write_bytes(path.read_bytes()[:-1]+b'X')
        saved = self.backup/'Library/Band/Two.zip'
        saved.write_bytes(saved.read_bytes()+b'trailing edit')
        issues = {a['name']:a['status'] for a in report.quick_check()['albums']}
        self.assertEqual(issues, {'Band/One':'Library files changed','Band/Two':'ZIP or receipt differs'})
        saved.unlink()
        self.assertEqual(report.quick_check()['albums'][1]['status'], 'Missing ZIP')

    def test_two_verified_album_zips_and_empty_rerun(self):
        self.stage_inputs('One','Two')
        with patch.object(archive,'create_verified_zip', wraps=archive.create_verified_zip) as bulk:
            self.ingest()
        self.assertEqual(bulk.call_count, 0, self.log.getvalue())
        rows = list(final._state()['finalized'].values())
        self.assertEqual(2,len(rows), self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()))
        self.assertFalse(mixie.load_review_queue())
        self.assertEqual(len({r['library']['path'] for r in rows}), 2)
        for row in rows:
            final._validate_archives(row)
            self.assertEqual(row['library_hashes'], sort.file_manifest(Path(row['library_root'])))
        for p in self.library.rglob('*.flac'):
            tags = File(p,easy=True)
            self.assertFalse({'discnumber','disctotal','totaldiscs'} & set(tags.keys()))
        layout.audit(final._root(), deep=True)
        with patch.object(mixie,'preview_album', side_effect=AssertionError('unnecessary repeat scan')):
            self.ingest()
        self.assertEqual(rows,list(final._state()['finalized'].values()))

    def test_failed_backup_keeps_stage_and_verification_retry_skips_provider(self):
        self.stage_inputs('Return')
        with patch.object(final,'_write_zip',side_effect=OSError('Out of space')):
            self.ingest()
        self.assertTrue(list(self.stage.rglob('*.flac')), self.log.getvalue())
        self.assertTrue(mixie._verified_imports())
        self.assertFalse(final._state()['finalized'])
        with patch.object(mixie,'preview_album',side_effect=AssertionError('repeat identification')):
            self.ingest()
        self.assertFalse(list(self.stage.rglob('*.flac')), self.log.getvalue())
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))))

    def test_redelivery_after_snapshot_never_deleted_and_tampered_zip_blocks_cleanup(self):
        self.stage_inputs('Hold')
        finish=final.finish_verified_albums
        def retain(*args, **kwargs):
            return finish(*args, **{**kwargs, 'allow_source_cleanup':False})
        with patch.object(final,'finish_verified_albums',side_effect=retain):
            self.ingest()
        row, = final._state()['finalized'].values()
        fresh = self.inbox / 'Download Hold'
        fresh.mkdir()
        (fresh/'new.txt').write_text('later download')
        path = Path(row['library']['path'])
        data = path.read_bytes()
        path.write_bytes(b'damaged')
        with self.assertRaises(final.FINALIZATION_ERRORS):
            final._validate_archives(row)
        count, problems = finish(mixie,tag.group_staged_albums(),allow_source_cleanup=True)
        self.assertTrue(problems)
        self.assertTrue(list(self.stage.rglob('*.flac')))
        path.write_bytes(data)
        final._validate_archives(row)
        count, problems = finish(mixie,tag.group_staged_albums(),allow_source_cleanup=True)
        self.assertFalse(problems)
        self.assertEqual('later download',(fresh/'new.txt').read_text())
        self.assertFalse(list(self.stage.rglob('*.flac')))

    def test_wrong_title_artist_and_slot_corrected_on_the_named_parent(self):
        self.release('parent', 'Circus Act', 'Catalog Artist', ['Opener', 'One Man Circus'])
        path = self.song('Partial', 'mislabeled.flac', 'Circus Act', 'Old Credit',
                         'Opener', 'parent-2', '1/2')
        before = sort.file_checksum(path)
        self.ingest()
        library = list(self.library.rglob('*.flac'))
        self.assertEqual(1,len(library),self.log.getvalue())
        tags = File(library[0],easy=True)
        self.assertEqual(['One Man Circus'],tags['title'])
        self.assertEqual(['Catalog Artist'], tags['artist'])
        self.assertEqual(['Catalog Artist'], tags['albumartist'])
        self.assertEqual(['Circus Act'],tags['album'])
        self.assertEqual(2,int(tags['tracknumber'][0].split('/')[0]))
        self.assertFalse({'discnumber','disctotal','totaldiscs'} & set(tags.keys()))
        self.assertFalse(mixie.load_review_queue())
        row, = final._state()['finalized'].values()
        self.assertIn(before.hex(), row['sources'][0]['stage_hashes'].values())

    def test_conflicting_editorial_titles_share_one_verified_slot_before_lookup(self):
        self.release('ed', 'Album (2023 Edit)', 'Artist', ['Short Title','Closer'])
        for name, title in [('one.flac','Short Title'), ('again.flac','Long Title (2024 edit)')]:
            self.song('A', name, 'Album (2023 Edit)', 'Artist', title, 'ed-1', '1/2')
        self.song('A','two.flac','Album (2023 Edit)','Artist','Closer','ed-2','2/2')
        inventories=[]
        def inspect(album, *args, **kwargs):
            inventories.append(len(album['tracks']))
            raise ValueError('Stop after local preparation.')
        with patch.object(mixie,'preview_album',side_effect=inspect):
            self.ingest()
        self.assertEqual([2],inventories,self.log.getvalue())
        self.assertEqual(1,len(mixie.load_review_queue()))
