"""Local album label ambiguity on old staging records and both ingest passes."""
from copy import deepcopy
from pathlib import Path
import subprocess
from unittest.mock import patch

import audio
import mixie
import mixie_finalizer as final
import mixie_staging as staging
import mixie_staging_match as pairing
import sort
import tag
import test_offline_staging as previous
from support import WorkspaceCase


class TagPairing(WorkspaceCase):
    add = previous.OfflineSorting.add
    run_stage = previous.OfflineSorting.run_stage

    def setUp(self):
        super().setUp()
        previous.enable_clean_layout(self)

    def old_stage(self):
        with patch.object(pairing, 'partitions', side_effect=lambda keys, evidence, **kw: {k:k for k in keys}):
            self.run_stage()

    def test_real_single_labels_regroup_with_zero_new_downloads_and_one_review_each(self):
        for i, album in enumerate(('Dirty Mind', 'Dirty Mind (Single)', 'Dirty Mind - Single',
                                   'Dirty Mind', 'Dirty Mind (Single)')):
            self.add(f'Drop{i}/song.flac', title='Dirty Mind', album=album,
                     artist='3OH!3' if i != 2 else '3oh3', tracknumber='1/1')
        dark = 'can u see me in the dark?'
        for i,(album,artist) in enumerate(((dark, 'Halestorm'), (dark, 'Halestorm & I Prevail'),
                                           (dark+' (Single)', 'Halestorm & I Prevail'))):
            self.add(f'Duet{i}/song.flac', album=album, artist=artist, title=dark, tracknumber='1/1')
        self.old_stage()
        old = staging.records()
        self.assertEqual(6,len(old))
        source = sort.file_manifest(self.inbox)
        old_origins = {p for plan in old.values() for p in staging._audio_origins(plan)}
        mixie.save_review_queue([dict(mixie._album_issue(a),status='needs_review')
                                 for a in tag.group_staged_albums().values()])
        with patch.object(subprocess,'run',side_effect=AssertionError('external process during staging')):
            self.run_stage()
            new = staging.records()
            self.assertEqual({'3OH!3 - Dirty Mind', 'Halestorm & I Prevail - can u see me in the dark_'}, set(new))
            self.assertEqual([3,5],sorted(len(p['tracks']) for p in new.values()))
            self.assertEqual(old_origins, {p for plan in new.values() for p in staging._audio_origins(plan)})
            self.assertEqual(2,len(mixie.load_review_queue()))
            for name, plan in new.items():
                self.assertEqual(len(plan['tracks']),len(list((self.stage/name).glob('*.flac'))))
            self.run_stage()
        self.assertEqual(new,staging.records())
        self.assertEqual(source,sort.file_manifest(self.inbox))
        self.assertEqual(2,len(tag.group_staged_albums()))

    def test_ambiguous_new_duet_reopens_a_solo_without_bridging_different_guests(self):
        for n, artist in enumerate(('Singer', 'Singer & Guest A', 'Singer & Guest B')):
            self.add(f'Drop{n}/track.flac', artist=artist, album='Signal',title='Signal')
            self.run_stage()
            if n==1:
                self.assertEqual(['Singer & Guest A - Signal'],list(staging.records()))
        self.assertEqual({'Singer - Signal','Singer & Guest A - Signal','Singer & Guest B - Signal'},set(staging.records()))
        records = staging.records()
        self.assertTrue(all(len(p['tracks'])==1 for p in records.values()))
        self.run_stage()
        self.assertEqual(records, staging.records())

    def test_unrelated_performers_other_tracks_and_non_single_positions_keep_separate_paths(self):
        for i,(artist,album,track,position) in enumerate((
            ('Original','Echo','Echo','1/1'), ('Cover','Echo (Single)','Echo','1/1'),
            ('Original & Guest','Echo (Single)','Echo (Live)','1/1'),
            ('Original','Echo - Single','Intro','1/4'),
            ('Group','Another Song','Another Song','4/10'),
            ('Group','Another Song (Single)','Another Song','1/1'))):
            self.add(f'Drop{i}/test.flac',artist=artist,album=album,title=track,tracknumber=position)
        self.run_stage()
        self.assertEqual(6,len(staging.records()))

    def test_volumes_catalogs_and_editions_keep_meaningful_tokens(self):
        titles=('Signal Fire', 'Sound Check', 'Blackout')
        albums=('Under the Covers Volume II','Under the Covers, Vol. II',
                'Under the Covers, Volume III','Under the Covers, Volume II (Live)',
                'Americana','Americana (ESCA 7393)', 'Americana (Deluxe)', 'Americana (Deluxe Edition)')
        for n, album in enumerate(albums):
            for i,t in enumerate(titles,1):
                self.add(f'Drop{n}/song{i}.flac',artist='Band',album=album,title=t,tracknumber=f'{i}/3')
        self.run_stage()
        plans = staging.records()
        self.assertEqual(6,len(plans))
        self.assertEqual([3,3,3,3,6,6],sorted(len(p['tracks']) for p in plans.values()))
        self.assertTrue(all(not (p['album']=='Americana' and p.get('album_labels')) for p in plans.values()))

    def test_real_typo_needs_independent_tracklist_overlap(self):
        for i,(album,titles) in enumerate((
            ('Midnight Signals',('Neon','Fall','Circuit')),
            ('Midngiht Signals',('Neon','Fall','Circuit')),
            ('Midnight Singals',('Night Drive','East','Roads')))):
            for n,t in enumerate(titles,1):
                self.add(f'Drop{i}/song{n}.flac',album=album,title=t)
        self.run_stage()
        self.assertEqual([3,6],sorted(len(p['tracks']) for p in staging.records().values()))

    def test_saved_choice_and_edited_copy_survive_pairing(self):
        for i, label in enumerate(('Dirty Mind','Dirty Mind (Single)','Dirty Mind - Single')):
            self.add(f'Drop{i}/song.flac', album=label, artist='3OH!3', title='Dirty Mind')
        self.old_stage()
        grouped = tag.group_staged_albums()
        album = next(a for (n,_),a in grouped.items() if n=='3OH!3 - Dirty Mind')
        issue = dict(mixie._album_issue(album),status='needs_review',manual_fields={'genre':'Pop'})
        mixie.save_review_queue([issue])
        edited = self.stage/'3OH!3 - Dirty Mind (Single)'/'song.flac'
        edited.write_bytes(b'owner edit')
        source = deepcopy(staging.records()['3OH!3 - Dirty Mind'])
        self.run_stage()
        self.assertEqual([issue],mixie.load_review_queue())
        self.assertEqual(source,staging.records()['3OH!3 - Dirty Mind'])
        self.assertEqual(b'owner edit',edited.read_bytes())
        self.assertEqual(3,len(staging.records()))

    def test_two_disjoint_near_titles_do_not_reopen_fingerprinted_tracks(self):
        for i,(album,title) in enumerate((('Shining Star','Intro'),('Shining, Star','Finale'))):
            self.add(f'Drop{i}/a.flac',album=album,title=title)
        self.run_stage()
        original=staging.records()
        with patch.object(staging, '_plans',side_effect=AssertionError('unrelated albums reopened')):
            self.run_stage()
        self.assertEqual(original,staging.records())

    def test_match_qualifiers_ambiguous_chain_and_credit_punctuation(self):
        singles = {('host','glow'),('guest & host','glow (single)'),('host and guest','glow - single')}
        matched = pairing.partitions(singles, lambda key: {(('glow',),True)})
        self.assertEqual(1,len(set(matched.values())))
        bands = {('florence','glow'),('florence and the machine','glow (single)')}
        self.assertEqual(2,len(set(pairing.partitions(bands,lambda key: {(('glow',),True)}).values())))
        tunes = {(('first',),False),(('second',),False),(('third',),False)}
        concerts = {('artist','concert (live at lyndon)'),('artist','concert (live at london)')}
        self.assertEqual(2,len(set(pairing.partitions(concerts,lambda key:tunes).values())))
        chain = {('band','morning light'),('band','mourning light'),('band','tourning light')}
        reports = []
        self.assertEqual(3,len(set(pairing.partitions(chain,lambda key:tunes,ambiguous=reports.append).values())))
        self.assertEqual([sorted(chain)],reports)


class PairingIngest(previous.StagingIngest):
    def test_equal_fingerprint_keeps_named_guest_and_remix_versions(self):
        previous.enable_clean_layout(self)
        titles = ('STARSTRUKK','STARSTRUKK (feat. Katy Perry)','STARSTRUKK (ft. Katy Perry)',
                  'STILLAROUND','STILLAROUND (BigMix Remix)')
        for i,title in enumerate(titles):
            self.song('Purchase',str(i)+'.flac','WANT (Deluxe)','3OH!3',title,
                      'same-guest' if i<3 else 'same-remix')
        submitted = []
        def stop(album, *args, **kwargs):
            submitted.extend(r['title'][0] for r in album['tracks'])
            raise ValueError('Fixture sent to review')
        with patch.object(mixie,'preview_album',side_effect=stop):
            self.ingest()
        self.assertEqual(4,len(submitted),self.log.getvalue())
        self.assertIn('STARSTRUKK',submitted)
        self.assertIn('STILLAROUND',submitted)
        self.assertIn('STILLAROUND (BigMix Remix)',submitted)
        self.assertTrue(set(submitted) & set(titles[1:3]))
        self.assertEqual(1,len(mixie.load_review_queue()))

    def test_all_three_singles_fingerprint_before_one_lookup_and_archive_every_source(self):
        previous.enable_clean_layout(self)
        title='can u see me in the dark?'
        artist='Halestorm & I Prevail'
        self.release('r',title,artist,[title],kind='Single')
        for folder,filename,album,credit in (('A duet','first.flac',title,artist),
                ('B store','second.flac',title+' (Single)',artist),('C rip','third.flac',title,'Halestorm')):
            self.song(folder,filename,album,credit,title,'r-1')
        expected = sort.file_manifest(self.inbox)
        with patch.object(subprocess,'run',side_effect=AssertionError('tag-only staging')):
            sort.stage_for_ingest(organize=True)
        name, = staging.records()
        self.assertEqual(3,len(staging.records()[name]['tracks']))
        inspected, identified = [], []
        def fingerprint(path):
            inspected.append(Path(path).name)
            return self.fingerprint(path)
        def identify(fp, api_key):
            self.assertEqual(3,len(inspected))
            self.assertEqual(1,len(staging.records()[name]['tracks']))
            identified.append(fp['fingerprint'])
            return self.identify(fp,api_key)
        with patch.object(audio,'fingerprint_audio',side_effect=fingerprint), patch.object(audio,'identify_audio',side_effect=identify):
            self.ingest()
        self.assertEqual(['fixture:r-1'],identified,self.log.getvalue())
        archived, = final._state()['finalized'].values()
        self.assertEqual(3,len(archived['sources']))
        for source in archived['sources']:
            for leaf,digest in source['stage_hashes'].items():
                self.assertEqual(expected[source['source_name']+'/'+leaf],digest)
        final._validate_archives(archived)
        self.assertEqual(1,len(list(self.library.rglob('*.flac'))))
        self.assertFalse(list(self.stage.iterdir()))
