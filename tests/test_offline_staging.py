"""Real tagged files through the offline sorter and the existing ingest/receipt pipeline."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch
import zipfile

from mutagen import File
import audio
import lookup
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_staging as staging
import sort
import tag
from support import WorkspaceCase, make_audio, make_cover
from test_final_metadata_stabilization import _ProviderCase
import test_album_delivery_policy as delivery


class OfflineSorting(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def add(self, path, *, title='Song', album='Night Shift', artist='Artist', **tags):
        values = dict(title=title, artist=artist, **tags)
        if album is not None:
            values['album'] = album
        return make_audio(self.inbox/path, **values)

    def run_stage(self):
        with patch.object(sys,'argv',['mixie.py','--stage-only']), redirect_stdout(StringIO()), \
             patch.object(mixie,'get_acoustid_client_key',side_effect=AssertionError('offline only')), \
             patch.object(lookup,'_musicbrainz_call',side_effect=AssertionError('offline only'),create=True):
            mixie.main()

    def test_two_discs_flat_duplicates_case_and_retry(self):
        first = self.add('Drop/Disc 1/First.flac',title='First',discnumber=1,tracknumber=1)
        second = self.add('Drop/Disc 2/Second.flac',title='Second',discnumber=2,tracknumber=1)
        shutil.copyfile(first, self.inbox/'Drop/01 First.flac')
        copy = self.inbox/'Drop/second.FLAC'
        shutil.copyfile(second, copy)
        f = File(copy,easy=True)
        f['comment'] = ['independent delivery']
        f.save()
        self.run_stage()
        folder=self.stage/'Artist - Night Shift'
        self.assertEqual(4,len(list(folder.rglob('*.flac'))))
        self.assertEqual({'Disc 1','Disc 2'},{p.name for p in folder.iterdir()})
        plan = staging.records()[folder.name]
        self.assertEqual([1,1,1,1],sorted(map(len,plan['tracks'].values())))
        self.assertEqual(4,len(next(iter(tag.group_staged_albums().values()))['tracks']))
        times = {p:p.stat().st_mtime_ns for p in folder.rglob('*')}
        self.run_stage()
        self.assertEqual(plan,staging.records()[folder.name])
        self.assertEqual(times,{p:p.stat().st_mtime_ns for p in folder.rglob('*')})

    def test_folder_fallback_and_loose_track_never_write_tags(self):
        p = self.add('Rip/Original Album/Disc 1/one.flac',album=None)
        q = self.add('Rip/Original Album/Disc 2/two.flac',album=None,title='Other')
        loose = self.add('loose.flac',album=None)
        before = [sort.file_checksum(path) for path in (p,q,loose)]
        self.run_stage()
        self.assertEqual({'Artist - Original Album','Unsorted'},set(staging.records()))
        self.assertEqual((),tag.read_track_metadata(self.stage/'Artist - Original Album/Disc 2/two.flac')['album'])
        self.assertTrue(staging.records()['Artist - Original Album']['provisional'])
        self.assertEqual(before,[sort.file_checksum(path) for path in (p,q,loose)])

    def test_album_artist_groups_compilation_and_keeps_namesakes_apart(self):
        self.add('Band A/one.flac',album='Radio',albumartist='Various Artists',artist='Band A',tracknumber=1)
        self.add('Band B/two.flac',album='Radio',albumartist='Various Artists',artist='Band B',tracknumber=2,title='B')
        self.add('Band A/own.flac',album='Hits',albumartist='Band A',artist='Band A')
        self.add('Band B/own.flac',album='Hits',albumartist='Band B',artist='Band B')
        self.run_stage()
        self.assertEqual({'Band A - Hits','Band B - Hits','Various Artists - Radio'},set(staging.records()))
        plan = staging.records()['Various Artists - Radio']
        self.assertEqual(2,len(plan['transactions']))
        self.assertEqual({'Band A','Band B'},{tag.read_track_metadata(x)['artist'][0]
                         for x in (self.stage/'Various Artists - Radio').glob('*.flac')})

    def test_different_audio_same_tags_is_preserved(self):
        self.add('A/one.flac',tracknumber=1)
        other = self.inbox/'B/one.flac'
        other.parent.mkdir()
        subprocess.run(['/usr/bin/ffmpeg','-nostdin','-v','error','-f','lavfi','-i',
                        'sine=frequency=730:duration=0.15','-n',str(other)],check=True)
        f = File(other,easy=True)
        for k,v in dict(title='Song',artist='Artist',album='Night Shift',tracknumber='1').items():
            f[k]=v
        f.save()
        self.run_stage()
        self.assertEqual(2,sum(len(p['tracks']) for p in staging.records().values()))
        self.assertTrue(all(len(origins)==1 for p in staging.records().values() for origins in p['tracks'].values()))

    def test_zip_preserves_case_distinct_members_and_original_bytes(self):
        a = self.add('a.flac',title='A',tracknumber=1)
        b = self.add('b.flac',title='B',tracknumber=2)
        z = self.inbox/'collection.zip'
        with zipfile.ZipFile(z,'w') as out:
            out.write(a,'Band/01.flac')
            out.write(b,'BAND/01.flac')
        a.unlink()
        b.unlink()
        before = sort.file_checksum(z)
        self.run_stage()
        plan, = staging.records().values()
        self.assertEqual(2,len(plan['tracks']))
        self.assertEqual(before,sort.file_checksum(z))
        self.assertEqual({'Band/01.flac','BAND/01.flac'},
            {s.split('/',1)[1] for paths in plan['tracks'].values() for s in paths})

    def test_older_staged_review_keeps_its_source_identity(self):
        self.add('old/file.flac')
        sort.sort_inbox()
        before = tag.group_staged_albums()
        album, = before.values()
        issue = mixie._album_issue(album)
        issue.update(status='needs_review',manual_fields={'genre':'Custom'})
        mixie.save_review_queue([issue])
        self.run_stage()
        self.assertEqual(before,tag.group_staged_albums())
        self.assertEqual([issue],mixie.load_review_queue())

    def test_stage_again_joins_new_tracks_before_first_identification(self):
        self.add('A/one.flac',title='First',tracknumber=1)
        self.run_stage()
        self.add('B/two.flac',title='Second',tracknumber=2)
        self.run_stage()
        groups=tag.group_staged_albums()
        self.assertEqual(1,len(groups))
        self.assertEqual(['Artist - Night Shift'],list(staging.records()))
        self.assertEqual(2,len(next(iter(groups.values()))['tracks']))

    def test_missing_position_one_equivalent_copy_and_distinct_album_artists(self):
        p=self.add('Rip/Band A/Hits/full.flac',artist='Band A',album='Hits',tracknumber=1)
        q=p.with_name('missing.flac')
        shutil.copyfile(p,q)
        f=File(q,easy=True)
        del f['tracknumber']
        f.save()
        self.add('Rip/Band B/Hits/one.flac',artist='Band B',album='Hits',tracknumber=1)
        self.run_stage()
        self.assertEqual({'Band A - Hits','Band B - Hits'},set(staging.records()))
        p=staging.records()['Band A - Hits']
        self.assertEqual([1,1],[len(paths) for paths in p['tracks'].values()])

    def test_two_unknown_loose_tracks_stay_independent_in_one_unsorted_folder(self):
        self.add('one.flac',album=None)
        self.add('two.flac',album=None)
        self.run_stage()
        self.assertEqual(['Unsorted'],list(staging.records()))
        self.assertEqual(2,len(tag.group_staged_albums()))

    def test_working_copy_interruption_recovers_and_preserves_edit(self):
        self.add('A/one.flac',tracknumber=1)
        self.add('B/two.flac',title='Two',tracknumber=2)
        with patch.object(staging,'_working_copy',side_effect=OSError('test disk full')):
            self.run_stage()
        self.assertFalse((self.stage/'Artist - Night Shift').exists())
        self.run_stage()
        p=self.stage/'Artist - Night Shift/one.flac'
        p.write_bytes(b'owner edit')
        self.run_stage()
        self.assertEqual(b'owner edit',p.read_bytes())
        self.assertFalse(tag.group_staged_albums())
        self.assertTrue((self.inbox/'A/one.flac').is_file())

    def test_previous_staging_mode_keeps_in_flight_albums_readable(self):
        self.add('A/one.flac',tracknumber=1)
        self.add('B/two.flac',title='Two',tracknumber=2)
        self.run_stage()
        mode=self.script/'.mixie_state/installers/album-staging-20261125/staging-mode.json'
        mode.parent.mkdir(parents=True)
        mode.write_text('"original"')
        self.add('New/fresh.flac',album='Another Album')
        self.run_stage()
        self.assertEqual({'Artist - Night Shift'},set(staging.records()))
        self.assertEqual({'Another Album','Night Shift'},{a['album'] for a in tag.group_staged_albums().values()})
        self.assertFalse((self.stage/'Artist - Another Album').exists())

    def test_case_variant_art_directories_preserve_each_distinct_extra(self):
        p = self.add('Rip/Album/one.flac')
        for folder, leaf, data in (('Artwork','front.jpg',b'front'),('artwork','back.jpg',b'back'),
                                    ('artwork','front.jpg',b'alternate scan')):
            side = p.parent/folder/leaf
            side.parent.mkdir(exist_ok=True)
            side.write_bytes(data)
        self.run_stage()
        view = self.stage/'Artist - Night Shift'
        self.assertEqual({b'front',b'back',b'alternate scan'},{f.read_bytes() for f in view.rglob('*.jpg')})
        sort._validate_payload_manifest(sort.file_manifest(view))


class StagingIngest(_ProviderCase):
    release = delivery.AlbumDeliveryTests.release
    named = delivery.AlbumDeliveryTests.named
    song = delivery.AlbumDeliveryTests.song
    identify = delivery.AlbumDeliveryTests.identify

    def setUp(self):
        super().setUp()
        self.names, self.alternatives = {}, {}
        self.cover = make_cover()
        self.log=StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def ingest(self):
        with patch.object(sys,'argv',['mixie.py','--auto-ingest']):
            mixie.main()

    def test_scattered_sources_and_duplicate_import_once_archive_all_then_cleanup(self):
        self.release('r','Night Shift','Artist',['First','Second'])
        a=self.song('Delivery A','one.flac','Night Shift','Artist','First','r-1','1/2')
        b=self.song('Delivery B','two.flac','Night Shift','Artist','Second','r-2','2/2')
        shutil.copyfile(a,b.parent/'another.flac')
        self.tokens['another.flac']='r-1'
        with patch.object(mixie,'preview_album',wraps=mixie.preview_album) as previews:
            self.ingest()
        self.assertEqual(1,previews.call_count,self.log.getvalue())
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))),self.log.getvalue())
        self.assertEqual([],list(self.inbox.iterdir()),self.log.getvalue())
        self.assertEqual([],list(self.stage.iterdir()),self.log.getvalue())
        row,=final._state()['finalized'].values()
        self.assertEqual(3,sum(len(t) for t in row['source_claims'].values()))
        self.assertEqual(2,len(row['tracks']))
        final._validate_archives(row)
        self.assertEqual({'Library':1,'Originals':2},layout.visible_tree(self.backup)['visible_zips'])
        with patch.object(mixie,'preview_album',side_effect=AssertionError('empty rerun must not rescan')):
            self.ingest()

    def test_unfinished_sibling_and_archive_failure_then_retry(self):
        self.release('r','Night Shift','Artist',['One','Two'])
        self.release('s','Other','Artist',['Other'])
        self.song('shared','one.flac','Night Shift','Artist','One','r-1','1/2')
        self.song('shared','other.flac','Other','Artist','Other','s-1','1/1')
        self.song('other delivery','two.flac','Night Shift','Artist','Two','r-2','2/2')
        old=mixie.preview_album
        def deferred(album,*a,**kw):
            if album['album']=='Other':
                raise ValueError('defer unrelated sibling')
            return old(album,*a,**kw)
        with patch.object(mixie,'preview_album',side_effect=deferred):
            self.ingest()
        self.assertEqual(['Other'],[q['album'] for q in mixie.load_review_queue()],self.log.getvalue())
        self.assertTrue((self.inbox/'shared/other.flac').is_file())
        self.assertFalse((self.stage/'Artist - Night Shift').exists())
        self.assertEqual(1,len(final._state()['finalized']),self.log.getvalue())
        with patch.object(final,'_write_zip',side_effect=OSError('unavailable archive')):
            self.ingest()
        self.assertEqual(2,len(list(self.inbox.iterdir())))
        self.ingest()
        self.assertFalse(list(self.inbox.iterdir()),self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()),self.log.getvalue())
        self.assertFalse(mixie.load_review_queue(),self.log.getvalue())


def enable_clean_layout(case):
    receipt = case.script/'.mixie_state/installers/album-folders-20261125/install.json'
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text('{"phase":"installed"}')


class CleanFolderTests(WorkspaceCase):
    add = OfflineSorting.add
    run_stage = OfflineSorting.run_stage

    def setUp(self):
        super().setUp()
        enable_clean_layout(self)

    def test_previously_staged_tracks_join_new_drop_in_one_physical_album(self):
        a = self.add('Download A/one.flac', title='One', tracknumber=1)
        self.add('Download B/two.flac', title='Two', tracknumber=2)
        sort.sort_inbox()
        c = self.add('Download C/three.flac', title='Three', tracknumber=3)
        shutil.copyfile(a,c.parent/'copy.flac')
        original = sort.file_manifest(self.inbox)
        self.run_stage()
        album = self.stage/'Artist - Night Shift'
        self.assertEqual([album],list(self.stage.iterdir()))
        self.assertEqual(4,len(list(album.glob('*.flac'))))
        self.assertEqual([4],[len(x['tracks']) for x in tag.group_staged_albums().values()])
        private = list(sort.original_store().iterdir())
        self.assertEqual(3,len(private))
        for path in private:
            self.assertEqual(sort.staging_provenance(path.name)['payload_hashes'],sort.file_manifest(path))
        state = staging.records()
        self.run_stage()
        self.assertEqual(original,sort.file_manifest(self.inbox))
        self.assertEqual(state,staging.records())

    def test_previous_direct_view_is_upgraded_and_source_move_resumes_after_interruption(self):
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        self.add('Purchase/one.flac',title='One',tracknumber=1)
        with patch.object(sort,'clean_album_layout',return_value=False):
            self.run_stage()
        old, = staging.records().values()
        # Materialize the previous release's direct-view record on its actual raw snapshot.
        source, = old['transactions']
        staging._save({old['import_name']:{**old, 'direct':source}})
        self.add('Another/two.flac',title='Two',tracknumber=2)
        with patch.object(sort,'_write_staging_provenance',side_effect=OSError('fixture power loss')):
            with self.assertRaises(OSError): self.run_stage()
        self.assertTrue(staging._location().with_name('source-relocation.json').exists())
        self.run_stage()
        self.assertEqual(['Artist - Night Shift'],[p.name for p in self.stage.iterdir()])
        self.assertEqual([2],[len(x['tracks']) for x in tag.group_staged_albums().values()])

    def test_review_paths_remain_exact_and_clean_browser_does_not_duplicate_pending_work(self):
        a = self.add('old/first.flac',title='One',tracknumber=1)
        self.add('old/second.flac',album='Other',title='Two',tracknumber=1)
        sort.sort_inbox()
        old = tag.group_staged_albums()
        issue = mixie._album_issue(next(iter(old.values())))
        issue.update(status='needs_review', manual_fields={'genre':'Synthwave'})
        mixie.save_review_queue([issue])
        queue=(self.script/'.needs_review.json').read_bytes()
        self.add('fresh/third.flac',album='Fresh',title='Three')
        self.run_stage()
        view = self.stage/'Albums'
        self.assertTrue(view.is_symlink())
        self.assertEqual({'Artist - Night Shift','Artist - Other','Artist - Fresh'},{p.name for p in view.iterdir()})
        self.assertEqual({'Night Shift','Other','Fresh'}, {x['album'] for x in tag.group_staged_albums().values()})
        self.assertEqual(3,sum(len(x['tracks']) for x in tag.group_staged_albums().values()))
        p=view/'Artist - Night Shift'/'first.flac'
        self.assertEqual(p.read_bytes(), a.read_bytes())
        p.write_bytes(b'edit in album browser')
        self.run_stage()
        self.assertEqual(b'edit in album browser',p.read_bytes())
        self.assertEqual(queue,(self.script/'.needs_review.json').read_bytes())
        self.assertEqual(a.read_bytes(), (self.stage/issue['import_name']/'first.flac').read_bytes())
        self.add('Albums/new.flac',album='Another')
        self.run_stage()
        self.assertIn('Another', {x['album'] for x in tag.group_staged_albums().values()})

    def test_adopted_plain_folder_is_sorted_and_never_submitted_twice(self):
        a=self.add('Old Name/one.flac',title='One')
        shutil.copytree(a.parent,self.stage/'Old Name')
        self.run_stage()
        self.run_stage()
        self.assertEqual(['Artist - Night Shift'],[p.name for p in self.stage.iterdir()])
        self.assertEqual(1,len(tag.group_staged_albums()))
        self.assertEqual(1,len(list(sort.original_store().iterdir())))


class CleanFolderIngest(StagingIngest):
    test_later_reencoded_purchase_archives_both_originals = delivery.AlbumDeliveryTests.test_reencoded_purchase_reuses_existing_bytes_and_archives_both_sources

    def setUp(self):
        super().setUp()
        enable_clean_layout(self)

    def test_one_intact_purchase_archives_and_retires_both_staging_and_original(self):
        self.release('r','Night Shift','Artist',['First','Second'])
        self.song('Album Download','first.flac','Night Shift','Artist','First','r-1','1/2')
        self.song('Album Download','second.flac','Night Shift','Artist','Second','r-2','2/2')
        self.ingest()
        self.assertFalse(list(self.inbox.iterdir()),self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()),self.log.getvalue())
        self.assertFalse(list(sort.original_store().iterdir()),self.log.getvalue())
        row, = final._state()['finalized'].values()
        final._validate_archives(row)
        self.assertEqual({'Library':1,'Originals':1},layout.visible_tree(self.backup)['visible_zips'])


class TagOnlyAlbumFolders(WorkspaceCase):
    add = OfflineSorting.add
    run_stage = OfflineSorting.run_stage

    def setUp(self):
        super().setUp()
        enable_clean_layout(self)

    def two_downloads(self):
        a = self.add('First/01 Sample.flac', album='Americana', artist='The Offspring', date='1998', tracknumber='1')
        second = self.add('Temporary/Americana.flac', album='Americana', artist='The Offspring', date='2001', tracknumber='1')
        with zipfile.ZipFile(self.inbox/'The Offspring.zip','w') as stream:
            stream.write(second, 'Americana/Americana.flac')
        shutil.rmtree(second.parent)
        return a

    def previous_split(self):
        self.two_downloads()
        self.run_stage()
        name, plan = next(iter(staging.records().items()))
        rows = list(sorted(plan['tracks']))
        # The folder names and source records match the previous install's split plans.
        split = {}
        original = (self.stage/name)
        second = name + ' [a6c3e2f87d]'
        (self.stage/second).mkdir()
        for index, leaf in enumerate(rows):
            owner = name if index == 0 else second
            source = plan['origins'][leaf].split('/',1)[0]
            p = deepcopy(plan)
            p['import_name'] = owner
            p['transactions'] = {source:plan['transactions'][source]}
            for field in ('tracks', 'origins', 'payload_hashes'):
                p[field] = {leaf:plan[field][leaf]}
            split[owner] = p
            if index:
                (original/leaf).rename(self.stage/owner/leaf)
        staging._save(split)
        return split

    def test_migrates_existing_split_with_no_new_imports_no_audio_and_one_pending_album(self):
        split = self.previous_split()
        before = sort.file_manifest(self.inbox)
        old = [dict(mixie._album_issue(a),status='needs_review',reason='old diagnostic')
               for a in tag.group_staged_albums().values()]
        self.assertEqual(2,len(old))
        mixie.save_review_queue(old)
        with patch.object(staging, '_audio_signature', side_effect=AssertionError('decoded hash during staging')), \
             patch.object(audio, 'inspect_audio', side_effect=AssertionError('fingerprinted during staging')), \
             patch.object(subprocess, 'run', side_effect=AssertionError('external tool during staging')):
            self.run_stage()
            snapshot = staging.records()
            self.run_stage()
        self.assertEqual(snapshot,staging.records())
        name = 'The Offspring - Americana'
        self.assertEqual([name],[d.name for d in self.stage.iterdir()])
        self.assertEqual(2,len(list((self.stage/name).glob('*.flac'))))
        self.assertEqual(2,len(snapshot[name]['transactions']))
        self.assertEqual([name],[i['import_name'] for i in mixie.load_review_queue()])
        self.assertEqual(2,len(mixie.load_review_queue()[0]['tracks']))
        self.assertEqual(old,json.loads((self.script/'.retired_reviews.json').read_bytes())['issues'])
        self.assertEqual(before,sort.file_manifest(self.inbox))

    def test_same_filename_different_years_and_release_ids_keeps_every_file_at_stage(self):
        for path, year in [('Purchase A/Disc 1/Song.flac','1998'),('Purchase B/Disc 1/Song.flac','2001')]:
            self.add(path,album='Americana',artist='The Offspring',albumartist='The Offspring',
                     date=year,musicbrainz_albumid='edition-'+year,tracknumber=1)
        with patch.object(subprocess,'run',side_effect=AssertionError('tag sorting launched an audio process')):
            self.run_stage()
        self.assertEqual(['The Offspring - Americana'],[p.name for p in self.stage.iterdir()])
        group, = tag.group_staged_albums().values()
        self.assertEqual({'1998','2001'},{r['date'][0] for r in group['tracks']})
        self.assertEqual(2,len(list(self.stage.rglob('*.flac'))))

    def test_saved_decision_is_never_rebound_during_migration(self):
        self.previous_split()
        album = next(a for (name,_),a in tag.group_staged_albums().items() if '[' in name)
        old = dict(mixie._album_issue(album),status='needs_review',manual_fields={'genre':'Punk'})
        old['source_fingerprint'] = mixie.review_fingerprint(old)
        mixie.save_review_queue([old])
        self.run_stage()
        self.assertEqual([old],mixie.load_review_queue())
        self.assertEqual(old['source_fingerprint'],mixie.review_fingerprint(old))

    def test_mixed_single_folder_separates_same_album_name_by_track_artist(self):
        self.add('Unsorted/a.flac', album='Greatest Hits', artist='Artist A')
        self.add('Unsorted/b.flac', album='Greatest Hits', artist='Artist B')
        self.run_stage()
        self.add('New/a2.flac', album='Greatest Hits', artist='Artist A')
        self.run_stage()
        self.assertEqual({'Artist A - Greatest Hits', 'Artist B - Greatest Hits'}, set(staging.records()))
        self.assertEqual(2, len(staging.records()['Artist A - Greatest Hits']['tracks']))

    def test_later_drop_inherits_unambiguous_album_artist_for_a_guest(self):
        self.add('First/one.flac', album='Duets', artist='Guest', albumartist='Host')
        self.run_stage()
        self.add('Second/two.flac', album='Duets', artist='Guest')
        self.run_stage()
        self.assertEqual(['Host - Duets'], [p.name for p in self.stage.iterdir()])
        self.assertEqual(2, len(staging.records()['Host - Duets']['tracks']))

    def test_migration_recovers_after_review_save_interruption(self):
        self.previous_split()
        issues = [dict(mixie._album_issue(a),status='needs_review') for a in tag.group_staged_albums().values()]
        mixie.save_review_queue(issues)
        with patch.object(mixie,'save_review_queue',side_effect=OSError('power loss')):
            with self.assertRaises(OSError):
                self.run_stage()
        self.assertTrue(staging._location().with_name('album-replacement.json').exists())
        self.run_stage()
        self.assertEqual(['The Offspring - Americana'],[p.name for p in self.stage.iterdir()])
        self.assertEqual(1,len(mixie.load_review_queue()))
        self.assertFalse(staging._location().with_name('album-replacement.json').exists())


class FingerprintPassTests(StagingIngest):
    def setUp(self):
        super().setUp()
        enable_clean_layout(self)

    def test_copies_with_different_tags_and_same_audio_checked_once_before_edition(self):
        name = 'The Offspring - Americana'
        self.release('r','Americana','The Offspring',['First','Second'])
        first = self.song('A','one.flac','Americana','The Offspring','First','r-1','1/2')
        self.song('B','two.flac','Americana','The Offspring','Second','r-2','2/2')
        duplicate = self.inbox/'B/renamed.flac'
        shutil.copyfile(first,duplicate)
        tags = File(duplicate, easy=True)
        tags['date'] = '2001'
        del tags['tracknumber']
        tags.save()
        self.tokens[duplicate.name] = 'r-1'
        expected = sort.file_manifest(self.inbox)
        with patch.object(subprocess,'run',side_effect=AssertionError('stage must only use tags')):
            sort.stage_for_ingest(organize=True)
        self.assertEqual(3,len(list((self.stage/name).glob('*.flac'))))
        fingerprints, lookups, edition_inventory = [], [], []
        def fingerprint(path):
            fingerprints.append(Path(path).name)
            return self.fingerprint(path)
        def identify(fp, api_key):
            self.assertEqual(3,len(fingerprints))
            self.assertEqual(2,len(list((self.stage/name).glob('*.flac'))))
            lookups.append(fp['fingerprint'])
            return self.identify(fp,api_key)
        nominate = mixie._nominate_named_album_releases
        def edition(*args, **kwargs):
            edition_inventory.append(len(list((self.stage/name).glob('*.flac'))))
            return nominate(*args, **kwargs)
        with patch.object(audio,'fingerprint_audio',side_effect=fingerprint), \
             patch.object(audio,'identify_audio',side_effect=identify), \
             patch.object(mixie,'_nominate_named_album_releases',side_effect=edition), \
             patch.object(staging,'_audio_signature',side_effect=AssertionError('extra comparison not permitted')):
            self.ingest()
        self.assertEqual(sorted(['one.flac','two.flac','renamed.flac']),sorted(fingerprints),self.log.getvalue())
        self.assertEqual(['fixture:r-1','fixture:r-2'], sorted(lookups),self.log.getvalue())
        self.assertTrue(all(n == 2 for n in edition_inventory))
        self.assertFalse(list(self.stage.iterdir()),self.log.getvalue())
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))))
        archived, = final._state()['finalized'].values()
        self.assertEqual(3,sum(map(len,archived['source_claims'].values())))
        self.assertEqual(2,len(archived['sources']))
        for source in archived['sources']:
            for leaf,h in source['stage_hashes'].items():
                self.assertEqual(expected[source['source_name']+'/'+leaf],h)
        final._validate_archives(archived)

    def test_unique_audio_reprises_and_failed_fingerprints_survive_with_single_review(self):
        rows = [('first',1,'a'),('copy',1,'a'),('other recording',1,'b'),('intentional reprise',3,'a'),
                ('unreadable fingerprint',4,'error')]
        for name, pos, identity in rows:
            self.song('Purchase',name+'.flac','Americana','The Offspring','Song',identity,str(pos))
        def fp(path):
            token = self.tokens[Path(path).name]
            if token == 'error':
                raise ValueError('Unsupported fingerprint')
            return {'duration':0.15,'fingerprint':token}
        submitted = []
        def fail_preview(album,*args,**kwargs):
            submitted.extend(Path(r['path']).name for r in album['tracks'])
            raise ValueError('Synthetic provider outage')
        before = sort.file_manifest(self.inbox)
        with patch.object(audio,'fingerprint_audio',side_effect=fp), \
             patch.object(mixie,'preview_album',side_effect=fail_preview):
            self.ingest()
            self.assertEqual(1,len(mixie.load_review_queue()),self.log.getvalue())
            self.assertEqual(4,len(submitted))
            self.assertIn('other recording.flac',submitted)
            self.assertIn('intentional reprise.flac',submitted)
            self.assertIn('unreadable fingerprint.flac',submitted)
            self.assertEqual(4,len(list(self.stage.rglob('*.flac'))))
            self.ingest()
        self.assertEqual(1,len(mixie.load_review_queue()),self.log.getvalue())
        self.assertEqual(before,sort.file_manifest(self.inbox))

    def test_fingerprints_select_the_lossless_copy_for_a_matching_wav_and_mp3(self):
        import mixie_fingerprint_copies as copies
        from types import SimpleNamespace
        from unittest.mock import Mock
        from mutagen.id3 import TIT2, TALB, TPE1, TRCK
        self.song('Drop MP3','one.mp3','Night Shift','Artist','Song','r-1')
        wav = make_audio(self.inbox/'Drop WAV/one.wav')
        native = File(wav)
        for frame, text in [(TIT2,'Song'),(TALB,'Night Shift'),(TPE1,'Artist'),(TRCK,'1')]:
            native.tags.add(frame(encoding=3,text=text))
        native.save()
        sort.stage_for_ingest(organize=True)
        # MP3 encoders introduce padding. Exercise the quality choice for two
        # deliveries whose complete durations are reported as equal.
        with patch.object(audio,'inspect_audio',return_value=({'fingerprint':'same','duration':0.15},None)), \
             patch.object(copies,'File',wraps=File) as media:
            def read(path):
                obj = File(path)
                stub = Mock(spec=type(obj))
                stub.info = SimpleNamespace(length=0.15,channels=1,sample_rate=44100,
                                            bits_per_sample=16,bitrate=128000)
                return stub
            media.side_effect=read
            album, = tag.group_staged_albums().values()
            copies.prepare(album,set(),[])
        self.assertEqual(['one.wav'],[Path(r['path']).name for r in album['tracks']])
        p, = staging.records().values()
        self.assertEqual(2,len(p['tracks']['one.wav']))


def stage_test_redelivery(source_name, *, duplicate_plan=False):
    """Recreate a changed delivery occurrence and, optionally, its already-published sibling."""
    from uuid import uuid4
    source = sort.staging_import_name(source_name, 'directory')
    record = sort.staging_provenance(source, verify_payload=False)
    previous = record['transaction_id']
    current = {**record, 'transaction_id': uuid4().hex,
               'payload_hashes': sort.file_manifest(sort.delivery_folder(record))}
    sort._write_staging_provenance(source, current)
    if duplicate_plan:
        albums = staging.records()
        added = staging._plans({source:current}, albums)
        staging._save({**albums, **added})
        for plan in added.values():
            staging._build(plan, {source:current})
    return source, previous, current['transaction_id']


class StagingRedeliveryTests(WorkspaceCase):
    add = OfflineSorting.add
    run_stage = OfflineSorting.run_stage

    def setUp(self):
        super().setUp()
        enable_clean_layout(self)

    def first_drop(self):
        self.add('Band rip/one.flac', title='One', tracknumber=1)
        self.add('Mixed drop/two.flac', title='Two', tracknumber=2)
        self.run_stage()
        return self.stage/'Artist - Night Shift'

    def test_mixed_download_and_missing_working_folder_recover_without_new_inbox_entries(self):
        folder = self.first_drop()
        source, previous, current = stage_test_redelivery('Band rip', duplicate_plan=True)
        self.assertEqual(2,len(staging.records()))
        original = sort.file_manifest(self.inbox)
        shutil.rmtree(folder)  # Simulate the missing old working folder in the submitted report.
        with patch.object(subprocess,'run',side_effect=AssertionError('audio tool during regrouping')):
            self.run_stage()
            plan, = staging.records().values()
            self.run_stage()
        self.assertEqual(plan,staging.records()[folder.name])
        self.assertEqual([folder],list(self.stage.iterdir()))
        self.assertEqual(current,plan['transactions'][source])
        self.assertNotIn(previous,plan['transactions'].values())
        self.assertEqual({'one.flac','two.flac'},set(plan['tracks']))
        self.assertEqual(2,len(staging._audio_origins(plan)))
        self.assertEqual(original,sort.file_manifest(self.inbox))

    def test_new_tracks_in_replacement_download_also_reach_staging(self):
        folder = self.first_drop()
        new = self.add('Band rip/three.flac',album='New Album',title='Three',tracknumber=1)
        source = sort.staging_import_name('Band rip','directory')
        shutil.copy2(new,sort.original_store()/source/new.name)
        _,_,current = stage_test_redelivery('Band rip')
        self.run_stage()
        albums = staging.records()
        self.assertEqual({folder.name,'Artist - New Album'},set(albums))
        self.assertTrue(all(p['transactions'][source] == current for p in albums.values()))
        self.assertEqual(3,sum(len(p['tracks']) for p in albums.values()))

    def test_changed_recording_keeps_previous_working_file_and_does_not_rebind_old_plan(self):
        folder = self.first_drop()
        old = staging.records()[folder.name]
        original = sort.file_manifest(folder)
        source = sort.staging_import_name('Band rip','directory')
        changed = self.inbox/'Band rip/one.flac'
        tags = File(changed,easy=True)
        tags['title']='Replacement Recording'
        tags.save()
        shutil.copyfile(changed,sort.original_store()/source/changed.name)
        stage_test_redelivery('Band rip')
        self.run_stage()
        self.assertEqual(old,staging.records()[folder.name])
        self.assertEqual(original,sort.file_manifest(folder))
        self.assertEqual(2,len(staging.records()))

    def test_unavailable_download_and_working_copy_edit_retain_previous_folders(self):
        folder = self.first_drop()
        old = staging.records()[folder.name]
        stage_test_redelivery('Band rip',duplicate_plan=True)
        (folder/'two.flac').write_bytes(b'user-edited working copy')
        self.run_stage()
        self.assertEqual(old,staging.records()[folder.name])
        self.assertEqual(b'user-edited working copy',(folder/'two.flac').read_bytes())

    def test_protected_current_sibling_keeps_ownership_and_exclusive_tracks(self):
        folder = self.first_drop()
        stage_test_redelivery('Band rip',duplicate_plan=True)
        old = staging.records()
        pending, = tag.group_staged_albums().values()
        issue = dict(mixie._album_issue(pending),status='needs_review',manual_fields={'genre':'Saved'})
        issue['source_fingerprint']=mixie.review_fingerprint(issue)
        mixie.save_review_queue([issue])
        self.run_stage()
        self.assertEqual(old,staging.records())
        self.assertEqual([issue],mixie.load_review_queue())
        self.assertEqual(issue['source_fingerprint'],mixie.review_fingerprint(issue))
        self.assertTrue((folder/'two.flac').exists())

    def test_source_move_for_a_new_occurrence_ignores_a_stale_direct_view(self):
        self.add('Band rip/one.flac',title='One',tracknumber=1)
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        with patch.object(sort,'clean_album_layout',return_value=False):
            self.run_stage()
        before, = staging.records().values()
        self.assertTrue(before['direct'])
        source,_,current = stage_test_redelivery('Band rip')
        self.run_stage()
        after, = staging.records().values()
        self.assertNotIn('direct',after)
        self.assertEqual(current,after['transactions'][source])
        self.assertTrue((sort.original_store()/source/'one.flac').is_file())
        self.assertFalse(staging._location().with_name('source-relocation.json').exists())

    def test_organized_review_preserves_its_paths_while_unused_raw_directories_move(self):
        self.add('Band rip/one.flac',title='One',tracknumber=1)
        self.add('Mixed drop/two.flac',title='Two',tracknumber=2)
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        with patch.object(sort,'clean_album_layout',return_value=False):
            self.run_stage()
        album, = tag.group_staged_albums().values()
        issue = dict(mixie._album_issue(album),status='needs_review',manual_fields={'genre':'Saved'})
        issue['source_fingerprint']=mixie.review_fingerprint(issue)
        mixie.save_review_queue([issue])
        self.run_stage()
        self.assertEqual(['Artist - Night Shift'],[p.name for p in self.stage.iterdir()])
        self.assertEqual(2,len(list(sort.original_store().iterdir())))
        self.assertEqual([issue],mixie.load_review_queue())
        self.assertEqual(issue['source_fingerprint'],mixie.review_fingerprint(issue))

    def test_failed_publication_resumes_using_new_occurrence(self):
        self.first_drop()
        source,_,current = stage_test_redelivery('Band rip',duplicate_plan=True)
        # Force a rebuild by giving the previously active working album no folder.
        shutil.rmtree(self.stage/'Artist - Night Shift')
        with patch.object(staging,'_working_copy',side_effect=OSError('unplugged drive')):
            with self.assertRaises(OSError):
                self.run_stage()
        self.assertTrue(staging._location().with_name('album-replacement.json').exists())
        self.run_stage()
        plan, = staging.records().values()
        self.assertEqual(current,plan['transactions'][source])
        self.assertEqual(2,len(plan['tracks']))
        self.assertFalse(staging._location().with_name('album-replacement.json').exists())


class RedeliveryIngest(StagingIngest):
    def test_reconciled_album_identified_once_and_both_physical_downloads_archived(self):
        enable_clean_layout(self)
        self.release('r','Night Shift','Artist',['One','Two'])
        self.song('Band rip','one.flac','Night Shift','Artist','One','r-1','1/2')
        self.song('Mixed drop','two.flac','Night Shift','Artist','Two','r-2','2/2')
        sort.stage_for_ingest(organize=True)
        source,previous,current = stage_test_redelivery('Band rip',duplicate_plan=True)
        with patch.object(mixie,'preview_album',wraps=mixie.preview_album) as identify:
            self.ingest()
        self.assertEqual(1,identify.call_count,self.log.getvalue())
        row, = final._state()['finalized'].values()
        self.assertEqual(2,len(row['sources']))
        pins = row['import_receipt']['source_manifest']['provenance']['transactions']
        self.assertEqual(current,pins[source])
        self.assertNotIn(previous,pins.values())
        final._validate_archives(row)
        self.assertFalse(list(self.stage.iterdir()),self.log.getvalue())
        self.assertFalse(list(self.inbox.iterdir()))
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))))
