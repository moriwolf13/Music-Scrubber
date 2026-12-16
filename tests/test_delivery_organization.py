"""Real disposable files through staging, planning, tagging and publication."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import hashlib
import os
import subprocess
import sys
from unittest.mock import patch

from mutagen import File
from mutagen.id3 import TALB, TPE1, TIT2, TRCK
import audio
import lookup
import mixie
import mixie_archive_layout as layout
import ingest.duplicates as mixie_batch_duplicates
import mixie_source_librarian
import sort
import tag
from support import WorkspaceCase, make_audio, make_cover


class DeliveryOrganizationTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.folder = self.inbox / 'Delivery' / 'Night Shift'
        self.folder.mkdir(parents=True)
        self.cover = make_cover()
        (self.folder / 'cover.png').write_bytes(self.cover['data'])
        self.stack.enter_context(redirect_stdout(StringIO()))
        self.stack.enter_context(patch.object(audio, 'audit_tracks', side_effect=self.audits))
        self.unavailable = False

    def audits(self, paths, *args, **kwargs):
        result = []
        for path in paths:
            self.assertTrue(audio.validate_audio(path)[0])
            evidence = {'fingerprint': {'duration': .15, 'fingerprint': 'fixture'},
                        'complete': not self.unavailable, 'lookup_state': 'complete', 'errors': []}
            if self.unavailable:
                evidence.update(lookup_state='unavailable', errors=[{'stage':'acoustid','retryable':True}])
            result.append({'path':path, 'status':'lookup_unavailable' if self.unavailable else 'needs_review',
                           'assessment':{'status':'unidentified','complete':not self.unavailable,
                                         'errors':evidence['errors'],'candidates':[]}, 'evidence':evidence})
        return result

    def add(self, title, position, artist='Night Crew', filename=None, **fields):
        if position:
            fields['tracknumber'] = position
        return make_audio(self.folder / (filename or (title + '.flac')), title=title, artist=artist,
                          album='Night Shift', **fields)

    def staged_albums(self):
        sort.sort_inbox()
        return tag.group_staged_albums()

    def publish(self):
        album, = self.staged_albums().values()
        plan = mixie.preview_album(album, 'test', auto_mode=True)
        source = {r['path']:sort.file_checksum(r['path']) for r in album['tracks']}
        receipt = mixie.test_album_plan(plan, album, commit=True, auto=True)
        self.assertTrue(all(sort.file_checksum(p) == h for p,h in source.items()))
        self.assertTrue(all(i['identity'] is None for i in receipt.input_map.values()))
        return plan, receipt, {p.name: p for p in map(Path,receipt) if p.suffix in ('.flac','.wav','.aiff')}

    def test_one_of_eighteen_retains_parent_and_exact_source(self):
        self.add('Track seven','07/18')
        plan,receipt,tracks = self.publish()
        output = tracks['07 - Track seven.flac']
        self.assertEqual('Night Shift (Incomplete, 1 of 18)',output.parent.name)
        self.assertEqual({18},tag.get_track_totals(tag.read_track_metadata(output)))
        self.assertTrue(receipt.evidence['partial'])
        self.assertEqual('source_partial', plan['source_confidence']['edition'])

    def test_no_parent_total_or_position_is_invented(self):
        self.add('A loose song',None)
        plan,_,tracks = self.publish()
        output = tracks['A loose song.flac']
        self.assertEqual('Night Shift (Incomplete, 1 of unknown)',output.parent.name)
        self.assertIsNone(plan['release_totals']['album_total'])
        self.assertEqual((),tag.read_track_metadata(output)['track_number'])
        self.assertEqual(set(),tag.get_track_totals(tag.read_track_metadata(output)))

    def test_gapped_game_soundtrack_preserves_individual_credits(self):
        for i, n in enumerate((2,5,9),1):
            self.add(f'Radio {i}',str(n),f'DJ {i}')
        plan,_,tracks = self.publish()
        self.assertTrue(plan['partial'])
        for p in tracks.values():
            tags = tag.read_track_metadata(p)
            self.assertEqual(('Various Artists',), tags['album_artist'])
            self.assertTrue(tags['artist'][0].startswith('DJ '))
            self.assertFalse(tags['track_total'])
            self.assertFalse(tags['disc_total'])

    def test_four_of_ten_preserves_gaps_and_final_cover(self):
        for i in (2,4,6,10):
            self.add(f'Outtake {i}',f'{i}/10')
        _, receipt, tracks = self.publish()
        self.assertEqual(4,len(receipt.input_map))
        for p in tracks.values():
            self.assertEqual('Night Shift (Incomplete, 4 of 10)',p.parent.name)
            self.assertEqual({10},tag.get_track_totals(tag.read_track_metadata(p)))
            self.assertEqual(self.cover['data'],File(p).pictures[0].data)

    def test_twenty_three_of_thirty_four_keeps_every_supplied_position(self):
        positions = [*range(1, 23), 34]
        for i in positions:
            self.add(f'Cue {i}', f'{i}/34')
        _,receipt,tracks = self.publish()
        self.assertEqual(23, len(receipt.input_map))
        self.assertEqual({'Night Shift (Incomplete, 23 of 34)'}, {p.parent.name for p in tracks.values()})
        reopened = [tag.read_track_metadata(p) for p in tracks.values()]
        self.assertEqual(set(positions), {int(tag.parse_track_number(r['track_number'])[0]) for r in reopened})
        self.assertTrue(all(tag.get_track_totals(r) == {34} for r in reopened))

    def test_normal_gui_child_ingest_archives_partial_and_retains_unresolved_delivery(self):
        self.add('Track seven', '7/18')
        uncertain = self.inbox / 'Uncertain' / 'Second Album'
        for i in (1, 2):
            make_audio(uncertain / f'Unknown {i}.flac', title=f'Unknown {i}', artist='Other',
                       album='Second Album', tracknumber=str(i))
        (uncertain / 'cover.png').write_bytes(self.cover['data'])
        (self.script / '.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        layout.activate(self.backup)
        report = StringIO()
        with (patch.object(sys, 'argv', ['mixie.py']), patch.dict(os.environ, {'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}),
              patch.object(lookup, 'discover_release_candidates', return_value=[]),
              patch.object(mixie, 'input', side_effect=AssertionError('GUI child requested terminal input')),
              redirect_stdout(report)):
            mixie._main('1')
        output = report.getvalue()
        self.assertIn('Success: 1', output, output)
        self.assertIn('Deferred: 1', output, output)
        self.assertIn('Errors: 0', output, output)
        self.assertIn('Library destinations verified: 1', output)
        self.assertIn('Purged: 1', output)
        self.assertEqual(['Second Album'], [r['album'] for r in mixie.load_review_queue()])
        self.assertEqual({'Originals':0, 'Library':1}, layout.audit(self.backup, deep=True)['visible_zips'])
        self.assertEqual([], layout.audit(self.backup)['nonconforming_files'])
        self.assertTrue(uncertain.is_dir())
        self.assertFalse(self.folder.exists())

    def test_transport_outage_with_decoded_coherent_source(self):
        self.unavailable = True
        for i in (1,2,3): self.add(f'Night {i}',f'{i}/3')
        plan,receipt,_ = self.publish()
        self.assertTrue(receipt.evidence['source_confidence']['provider_incomplete'])
        self.assertFalse(plan['identities'])

    def test_weak_candidate_is_distinct_from_strong_version_conflict(self):
        p = self.add('Night','7/18')
        album, = self.staged_albums().values()
        audits = self.audits([album['tracks'][0]['path']])
        alt = {'status':'probable','details':{'title':'Night (Live)'}, 'reasons':['low_confidence']}
        audits[0]['assessment']['candidates'] = [alt]
        arguments = (album, audits, {'provenance':{'state':'committed'}}, 'snapshot', p.parent)
        self.assertIsNotNone(mixie_source_librarian.propose_source_album(*arguments))
        alt.update(status='verified', reasons=[])
        reasons = []
        self.assertIsNone(mixie_source_librarian.propose_source_album(*arguments,reasons=reasons))
        self.assertIn('Live',reasons[0])

    def test_overstated_complete_plan_fails_revalidation(self):
        self.add('Night','2/18')
        album, = self.staged_albums().values()
        plan = mixie.preview_album(album,'test',auto_mode=True)
        plan['partial'] = False
        with self.assertRaisesRegex(ValueError,'changed'):
            mixie.test_album_plan(plan,album,commit=True,auto=True)
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_partial_redelivery_without_parent_count_preserves_the_same_three_slots(self):
        for n in (3, 6, 12):
            self.add(f'Track {n}', str(n), artist=f'Performer {n}', albumartist='Various Artists')
        first, _, _ = self.publish()
        self.assertTrue(first['partial'])
        original = sort.file_manifest(self.library)
        self.publish()
        self.assertEqual(original, sort.file_manifest(self.library))

    def test_partial_redelivery_reuses_exact_files_and_protects_different_subset(self):
        self.add('Track seven','7/18')
        self.publish()
        original = sort.file_manifest(self.library)
        self.publish()
        self.assertEqual(original, sort.file_manifest(self.library))
        second = self.inbox/'New delivery'
        make_audio(second/'Track eight.flac', title='Track eight', artist='Night Crew',
                   album='Night Shift', tracknumber='8/18')
        (second/'cover.png').write_bytes(self.cover['data'])
        album, = (a for a in self.staged_albums().values() if a['tracks'][0]['title'] == ('Track eight',))
        plan = mixie.preview_album(album,'test',auto_mode=True)
        with self.assertRaisesRegex(ValueError,'partial album has different files'):
            mixie.test_album_plan(plan,album,commit=True,auto=True)
        self.assertEqual(original, sort.file_manifest(self.library))

    def test_wave_and_aiff_verify_art_unknown_genre_and_unchanged_audio(self):
        for index, ext in enumerate(('wav','aiff'),1):
            p = self.folder / f'Part {index}.{ext}'
            subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i',
                            f'sine=frequency={index*440}:duration=0.15','-n',str(p)],check=True)
            item = File(p)
            if item.tags is None: item.add_tags()
            for cls,value in ((TPE1,'Night Crew'),(TALB,'Night Shift'),(TIT2,f'Part {index}'),(TRCK,f'{index}/2')):
                item.tags.add(cls(encoding=3,text=[value]))
            item.save()
        _,_,tracks = self.publish()
        self.assertEqual(2,len(tracks))
        for p in tracks.values():
            self.assertEqual(('Unknown',),tag.read_track_metadata(p)['genre'])
            self.assertEqual(self.cover['data'],File(p).tags.getall('APIC')[0].data)

    def test_extra_split_is_disjoint_and_fully_accounts_for_delivery(self):
        for i in (1,2,3): self.add(f'Song {i}',f'{i}/3')
        self.add('Song 2 (Single)','1/1')
        albums = list(self.staged_albums().values())
        self.assertEqual([3,1],sorted((len(a['tracks']) for a in albums),reverse=True))
        extra, = (a for a in albums if a.get('source_extra'))
        with self.assertRaisesRegex(ValueError,'extra songs'):
            mixie.preview_album(extra,'test',auto_mode=True)
        core, = (a for a in albums if a.get('split_core'))
        plan = mixie.preview_album(core,'test',auto_mode=True)
        receipt = mixie.test_album_plan(plan,core,commit=True,auto=True)
        self.assertEqual(3,len(receipt.input_map))
        self.assertTrue(extra['tracks'][0]['path'].is_file())
        claims = [r['path'] for a in albums for r in a['tracks']]
        self.assertEqual(4,len(set(claims)))
        self.assertEqual({p.name for p in self.folder.glob('*.flac')},{p.name for p in claims})

    def test_equivalent_lossless_single_compared_before_lookup(self):
        first = self.add('Radio','1/1')
        other_folder = self.inbox / 'Another delivery' / 'Night Shift'
        other_folder.mkdir(parents=True)
        second = other_folder / 'Radio.wav'
        subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-i',str(first),'-n',str(second)],check=True)
        row = dict(title=('Radio',),album=('Night Shift',),artist=('A',))
        groups = {(str(i),'Night Shift'):{'album':'Night Shift','tracks':[dict(row,path=p)]}
                  for i,p in enumerate((first,second))}
        index = mixie_batch_duplicates.BatchDuplicates(groups)
        self.assertEqual(1,len(index.representative))
        self.assertEqual(1,len(index.validated_mapping(next(iter(index.representative)))))
