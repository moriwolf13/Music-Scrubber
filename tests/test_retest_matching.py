"""Exercise retest failures with generated sound and an offline catalog."""
from copy import deepcopy
from pathlib import Path
import subprocess
from unittest.mock import patch

import audio
import lookup
import mixie_recording_tags as labels
import mixie_source_librarian as librarian
import sort
from ingest import source_sequence as sequence
from support import WorkspaceCase, make_audio, make_cover
from test_recording_tag_corrections import recording, snapshot


class RetestMedia(WorkspaceCase):
    def test_trailing_id3_retry_uses_checked_temporary_copy(self):
        path = make_audio(self.inbox/'song.flac')
        original = path.read_bytes()
        tagged = original + b'TAG' + bytes(125)
        path.write_bytes(tagged)
        seen = []
        run = audio._run_audio_process

        def provider(args, timeout):
            if Path(args[0]).name != 'fpcalc':
                return run(args, timeout)
            source = Path(args[-1])
            seen.append(source)
            if source == path:
                return subprocess.CompletedProcess(args, 3, '')
            self.assertEqual(source.read_bytes(), original)
            return subprocess.CompletedProcess(args, 0, '{"duration":0.15,"fingerprint":"test"}')

        tool = self.script/'.tools'/'fpcalc'
        tool.parent.mkdir(exist_ok=True)
        tool.touch()
        with patch.object(audio, 'script_folder', self.script), patch.object(audio, '_run_audio_process', provider):
            self.assertEqual(audio.fingerprint_audio(path)['fingerprint'], 'test')
            self.assertEqual(path.read_bytes(), tagged)
            self.assertEqual(len(seen), 2)
            self.assertFalse(seen[-1].exists())
            path.write_bytes(original[:-50] + tagged[-128:])
            with self.assertRaises(subprocess.CalledProcessError):
                audio.fingerprint_audio(path)
            self.assertEqual(len(seen), 3)

    def test_mp3_timing_is_checked_against_decoded_samples_only_on_disagreement(self):
        path = make_audio(self.inbox/'song.mp3')
        self.assertAlmostEqual(audio._mp3_duration(path, 19.65), .15, delta=.03)
        with patch.object(audio, '_run_audio_process') as run:
            self.assertEqual(audio._mp3_duration(path, .15), .15)
            run.assert_not_called()

    def test_existing_artwork_spelling_is_reused_only_for_equal_bytes(self):
        source = self.stage/'cover.jpg'
        target = self.library/'Artist'/'Album'/'Album Extras'/'Original Artwork'/'Cover.jpg'
        target.parent.mkdir(parents=True)
        source.write_bytes(b'same')
        target.write_bytes(b'same')
        assets = [dict(path=source, relative_path='Album Extras/Original Artwork/cover.jpg',
                       album='Album', album_artist='Artist')]
        plan, = sort.plan_album_assets(assets, self.stage)
        self.assertEqual(Path(plan['destination']), target)
        source.write_bytes(b'other')
        with self.assertRaises(FileExistsError):
            sort.plan_album_assets(assets, self.stage)
        self.assertEqual(target.read_bytes(), b'same')


class SuppliedSequence(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.album = dict(album='Sunset (Deluxe Edition)', tracks=[])
        self.audits = {}
        self.tracks = lookup.ReleaseTracklist()
        self.tracks.complete = True
        self.meta = dict(album='Sunset', album_artist='Band', release_id='r', status='Official')
        self.stack.enter_context(patch.object(lookup, 'get_release_metadata', return_value=self.meta))
        self.stack.enter_context(patch.object(lookup, 'get_release_tracklist', return_value=self.tracks))
        for i, (disc, n, title) in enumerate([(1, 1, 'Daybreak'), (1, 2, 'Noon'), (2, 1, 'Midnight')]):
            path = self.stage / f'{i}.flac'
            row = dict(path=path, title=(title,), artist=('Band',), album_artist=('Band',),
                       album=(self.album['album'],), track_number=(f'{n}/3',), track_total=(),
                       disc_number=(f'{disc}/2',), disc_total=(), date=('2020',), genre=('Rock',))
            self.album['tracks'].append(row)
            self.tracks.append(dict(recording_id=str(i), title=title, length='150', disc=disc, number=n,
                                    **{'artist-credit-phrase':'Band'}))
            self.audits[path] = dict(path=path, existing=row, **snapshot([
                recording(str(i), title, 'Band'), recording(f'other{i}', title, 'Unrelated'),
                recording(f'mix{i}', title, 'Band', disambiguation='360 Reality Audio mix')]))
        self.first = next(iter(self.audits.values()))

    def supported(self):
        return bool(sequence.corroborate(self.album, self.audits, ['r'])[0])

    def test_preserves_credits_and_repairs_combined_totals_without_claiming_a_pressing(self):
        plan = librarian.propose_source_album(self.album, list(self.audits.values()),
            {'provenance': {'import_name':'album'}}, 'test', self.stage, allow_preliminary=True,
            edition_ids=['r'], selected_cover=make_cover())
        self.assertTrue(plan['source_confidence']['supplied_sequence'])
        self.assertEqual(plan['release_totals']['track_totals'], {'1':2,'2':1})
        self.assertEqual(plan['identities'], {})
        self.assertEqual(plan['compatible_ids'], [])
        self.assertEqual([v['value'] for v in plan['proposals'] if v['field']=='track_total'], [2, 2, 1])
        self.assertFalse(any(v['field'] in ('title','artist') for v in plan['proposals']))

    def test_rejects_uncertain_or_duplicate_slots_and_conflicting_counts(self):
        row = self.album['tracks'][0]
        for change in (dict(track_number=('2',)), dict(disc_number=()), dict(track_total=('9',)),
                       dict(track_total=('?',)), dict(title=('Different song',)), dict(artist=('Stranger',))):
            with self.subTest(change=change), patch.dict(row, change):
                self.assertFalse(self.supported())

    def test_ambiguous_performances_and_unofficial_editions_stay_in_review(self):
        alternate = self.first['evidence']['recordings']['mix0']
        for version in ('live', 'alternate remix', 'demo', 'acoustic', 'instrumental', 'radio edit'):
            with self.subTest(version=version), patch.dict(alternate, disambiguation=version):
                self.assertFalse(self.supported())
        for change in (dict(status='Bootleg'), dict(album_artist='Stranger'), dict(album='Sunset (Live)')):
            with patch.dict(self.meta, change):
                self.assertFalse(self.supported())
        self.tracks.complete = False
        self.assertFalse(self.supported())

    def test_provider_errors_and_tampered_evidence_cannot_authorize_a_plan(self):
        for change in (dict(complete=False, errors=[{'code':'network'}]), dict(matches=[]),
                       dict(recordings={}), dict(candidates={'0':1.0})):
            with patch.dict(self.first['evidence'], change):
                self.assertFalse(self.supported())

    def test_track_and_album_version_words_are_distinct(self):
        self.assertEqual(sequence.album_base('Live Wire'), 'Live Wire')
        self.assertEqual(sequence.album_base('Sunset [non-remastered]'), 'Sunset')
        self.assertFalse(sequence._performance({'title':'Track (2011 Remaster)'},
                                               {'title':'Track (2018 Remaster)'}, False))
        self.assertFalse(sequence._performance({'title':'Track (Live 2005)'},
                                               {'title':'Track (Live 2010)'}, True))
        self.assertTrue(sequence._same_title('Mid-night (Bonus Track)', 'Midnight'))
        self.assertFalse(sequence._same_title('Intro II', 'Intro III'))
        self.assertTrue(sequence._dated_title('Song (2021)', dict(title='Song', disambiguation='2021 version')))
        self.assertFalse(sequence._dated_title('Song (2021)', dict(title='Song', disambiguation='2011 version')))
        self.assertTrue(sequence._same_session('Song (Live BBC Session / May 1998)', 'Song (BBC session, May 1998)'))
        self.assertFalse(sequence._same_session('Song (Live BBC Session / May 1998)', 'Song (BBC session, May 1999)'))

    def test_spelling_requires_an_exact_hit_and_no_conflicting_credits_or_versions(self):
        for title, variant in [('Still Walkin’', 'Still Walking (album version)'), ('Two Words (demo)', 'Two-Words')]:
            exact = recording('one', title, 'Band')
            other = recording('two', variant, 'Band')
            self.assertTrue(labels.supported_spelling(snapshot([exact, other]), title, 'Band'))
            self.assertFalse(labels.supported_spelling(snapshot([other]), title, 'Band'))
            for rival in (recording('other', variant, 'Stranger'), recording('other', variant + ' (live)', 'Band')):
                self.assertFalse(labels.supported_spelling(snapshot([exact, rival]), title, 'Band'))

    def test_padding_requires_common_offset_on_every_transition_and_a_normal_last_song(self):
        rows, slots, evidence = {}, {}, {}
        for n in range(1, 7):
            pos = (2, n)
            rows[pos] = dict(title=(f'Track {n}',))
            slots[pos] = dict(title=f'Track {n}', recording_id=str(n), length=100000)
            evidence[pos] = (96.7 if n < 6 else 100, [dict(recording_id=str(n))], None)
        offsets = sequence._bonus_disc_offsets(rows, slots, evidence)
        self.assertEqual(offsets, {(2, n) for n in range(1, 6)})
        for number, change in [(3, dict(length=1000)), (6, dict(length=104000)), (2, dict(recording_id='other'))]:
            with patch.dict(slots[2,number], change):
                self.assertFalse(sequence._bonus_disc_offsets(rows, slots, evidence))

    def test_repeated_recording_cannot_fill_two_distinct_positions(self):
        self.tracks[1]['title'] = 'Daybreak'
        self.album['tracks'][1]['title'] = ('Daybreak',)
        self.audits[self.stage/'1.flac'] = deepcopy(self.first)
        self.assertFalse(self.supported())

    def test_only_a_separately_labelled_video_disc_can_be_ignored(self):
        for track in self.tracks:
            track.update(disc=track['disc']+1, medium_format='CD')
        self.tracks.insert(0, dict(disc=1, number=1, medium_format='DVD-Video', title='Concert',
                                   recording_id='film', length='300000'))
        self.assertTrue(self.supported())
        self.assertEqual(self.tracks[1]['disc'], 2)
        for medium in ('CD', 'DVD-Audio', None):
            with patch.dict(self.tracks[0], medium_format=medium):
                self.assertFalse(self.supported())
        self.tracks.complete = False
        self.assertFalse(self.supported())

    def test_track_printed_with_asterisks_requires_the_actual_recording_title(self):
        self.tracks[0].update(title='Daybr***', recording_title='Daybreak')
        self.assertTrue(self.supported())
        self.tracks[0].update(recording_title='Daydream')
        self.assertFalse(self.supported())

    def test_no_hit_requires_precise_times_on_every_song_and_a_strong_majority(self):
        self.tracks.clear()
        self.album['tracks'].clear()
        self.audits.clear()
        for n in range(1, 9):
            path = self.stage/f'{n}.flac'
            title = f'Track {n}'
            row = dict(path=path, title=(title,), album=(self.album['album'],), album_artist=('Band',),
                       artist=('Band',), track_number=(str(n),))
            self.album['tracks'].append(row)
            self.tracks.append(dict(recording_id=str(n), title=title, length=str(n*1000), disc=1, number=n,
                                    **{'artist-credit-phrase':'Band'}))
            audit = snapshot([recording(str(n),title,'Band',length=n*1000)] if n <= 6 else [])
            audit['evidence']['fingerprint']['duration'] = n
            audit.update(status='needs_review', path=path, existing=row, details=None)
            self.audits[path] = audit
        matches, _ = sequence.corroborate(self.album, self.audits, ['r'])
        self.assertEqual(sum(t['timing_only'] for t in matches.values()), 2)
        with patch.dict(self.tracks[0], length='1080'):
            self.assertFalse(self.supported())
        with patch.dict(self.tracks[-1], title='Different title'):
            self.assertFalse(self.supported())
        with patch.dict(self.audits[self.stage/'6.flac']['evidence'], recordings={}, matches=[], candidates={}):
            self.assertFalse(self.supported())

    def test_good_layout_and_audio_rank_before_dozen_unrelated_tracklists(self):
        off = deepcopy(self.tracks)
        off[0]['number'] = 4
        evaluations = [dict(release_id=f'bad{i}', tracklist=off) for i in range(24)]
        evaluations.append(dict(release_id='r', tracklist=self.tracks))
        ids = sequence.edition_ids(self.album['tracks'], self.audits.values(), evaluations)
        self.assertEqual(ids[0], 'r')
        self.assertEqual(len(ids), 25)
