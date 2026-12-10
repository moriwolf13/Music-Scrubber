"""Regional releases, listening preferences, evidence display and local cover previews."""
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import audio
import lookup
import mixie
import mixie_config as config
import mixie_manual_edition as editions
import mixie_recording_tags as labels
import mixie_source_librarian as librarian
import mixie_tag_sequence as sequence
from support import WorkspaceCase
from test_recording_tag_corrections import recording, snapshot


class WorkstationTests(WorkspaceCase):
    def test_existing_settings_migrate_and_region_ranks_only_equivalent_releases(self):
        old = config.defaults()
        del old['release_region'], old['recording_edit']
        self.assertEqual('US', config.validate(old)['release_region'])
        self.assertEqual('explicit', old['recording_edit'])
        new = {**old, 'release_region': 'jp', 'recording_edit': 'clean'}
        self.assertEqual('JP', config.validate(new)['release_region'])
        self.assertEqual(0, config.region_rank({'country':'US', 'release-event-list': [
            {'area': {'iso-3166-1-code-list': ['JP']}}]}, 'JP'))
        releases = {key: dict(country=country, status='Official') for key, country in
                    [('b-intl','XW'), ('a-us','US'), ('c-jp','JP')]}
        release = dict(tracklist=[dict(disc='1', medium_format='Digital Media')])
        choices = [(key, release) for key in releases]
        issue = dict(album='Album', details=dict(releases=[dict(release_id=key, title='Album', **meta)
                                                          for key, meta in releases.items()]))
        with (patch.object(config, 'load', return_value=new),
              patch.object(lookup, 'get_release_metadata', side_effect=releases.__getitem__)):
            self.assertEqual('c-jp', mixie._preferred_music_release(choices, [], standard_us_digital=True)[0])
            self.assertEqual('b-intl', mixie._preferred_music_release(choices[:2], [], standard_us_digital=True)[0])
            self.assertEqual(['c-jp','b-intl','a-us'], [row['release_id'] for row in editions.candidates(issue)])
            issue['details']['releases'][1]['matched'] = {'[1, 1]':'a.flac'}
            self.assertEqual('a-us', editions.candidates(issue)[0]['release_id'])

    def test_edit_setting_needs_fingerprint_song_and_fifty_milliseconds(self):
        candidates = {name: recording(name, 'Song', 'Band', disambiguation=name, length=200000)
                      for name in ('clean', 'explicit')}
        def identify():
            return audio.assess_recording_candidates(dict(duration=200, fingerprint='fixture'),
                                                     dict(clean=.99, explicit=.99), candidates)
        with patch.object(config, 'load', return_value=dict(recording_edit='clean')):
            self.assertEqual('clean', identify()['details']['id'])
            candidates['clean']['length'] += 50
            self.assertEqual('clean', identify()['details']['id'])
            candidates['clean']['length'] += 1
            self.assertEqual('conflicting', identify()['status'])
            candidates['explicit']['length'] -= 40
            candidates['clean']['length'] = 200040
            self.assertEqual('conflicting', identify()['status'])
            candidates['clean'].update(length=200000, disambiguation='live')
            self.assertEqual('conflicting', identify()['status'])

    def test_named_release_guest_title_credit_and_manual_mapping(self):
        name, artist = 'Mighty', 'Caravan Palace'
        on_album = {'release-list':[{'id':'album','title':'<I°_°I>'}]}
        left = recording('main', name, artist+' feat. JFTH', **on_album)
        right = recording('also', name+' (feat JFTH)', artist, **on_album)
        audit = snapshot([left, right])
        result = labels.supported_labels(audit, right['title'], artist, '<I°_°I>')
        self.assertEqual((name, left['artist-credit-phrase']), (result['title'], result['artist']))
        tracks = [dict(title=name, disc='1', number='3', recording_id='main',
                       **{'artist-credit-phrase':left['artist-credit-phrase']})]
        source = {'a.flac':dict(title=(right['title'],), artist=(artist,))}
        def mapped():
            return editions.edition_draft(dict(album='<I°_°I>'), source, 'proof', 'album',
                                          tracks, {}, dict(album_artist=artist))['tracks']
        self.assertEqual(3, mapped()['a.flac']['number'])
        tracks[0]['artist-credit-phrase'] = artist+' feat. Another Guest'
        self.assertEqual({}, mapped())
        left['disambiguation'] = 'live'
        self.assertIsNone(labels.supported_labels(snapshot([left, right]), right['title'], artist, '<I°_°I>'))

    def test_edition_uses_close_supported_recording_and_retains_equally_timed_alternate(self):
        row = dict(title='Lone Digger', recording_id='studio', length=200000)
        studio = recording('studio', 'Lone Digger', 'Caravan Palace')
        other = recording('alt', 'Lone Digger (instrumental)', 'Caravan Palace')
        candidates = [dict(recording_id='studio', status='verified', details=studio, duration_difference=.005),
                      dict(recording_id='alt', status='verified', details=other, duration_difference=1.2)]
        def agrees():
            return sequence._on_edition(candidates, 'Lone Digger', 'Caravan Palace', row, 200)
        self.assertTrue(agrees())
        for delta in (.05, None):
            candidates[1]['duration_difference'] = delta
            self.assertFalse(agrees())
        candidates[1]['duration_difference'] = 1.2
        row['length'] = 200051
        self.assertFalse(agrees())

    def test_flag_only_the_unresolved_take_across_equivalent_rounded_and_precise_editions(self):
        tracks, audits, precise = [], {}, {}
        for n, title in enumerate(('One','Two','Three','Studio song','Other song'), 1):
            path = self.stage/f'{n}.flac'
            tracks.append(dict(path=path, title=(title,), artist=('Act',), album_artist=('Act',)))
            candidates = [recording(str(n), title, 'Act')]
            if n == 4:
                candidates.append(recording('instrumental', title+' (instrumental)', 'Act', length=700))
            if n == 5:
                rival = recording('live', title, 'Act', disambiguation='live')
                del rival['length']
                candidates.append(rival)
            audits[path] = dict(snapshot(candidates), path=path)
            precise[1,n] = dict(title=title, recording_id=str(n), length=150, disc='1', number=str(n))
        coarse = {slot:dict(track, length=1000) for slot,track in precise.items()}
        editions = {'precise':precise,'coarse':coarse}
        def refs(keys):
            for k in keys:
                yield k, dict(album='Album',album_artist='Act'), editions[k]
        def verify():
            corroborated = set()
            with patch.object(sequence.delivery,'_references',side_effect=refs):
                placement, _, _ = sequence.closest(dict(album='Album',tracks=tracks),audits,list(editions),
                                                   confirmed_labels=corroborated)
            self.assertFalse(placement)
            return corroborated
        self.assertEqual({self.stage/'4.flac'}, verify())
        coarse[1,4]['recording_id'] = 'different-take'
        self.assertEqual(set(), verify())

    def test_an_untimed_live_take_needs_review_before_borrowing_descriptive_tags(self):
        studio = recording('studio', 'Song', 'Act')
        live = recording('live', 'Song', 'Act', disambiguation='live')
        del live['length']
        self.assertIsNone(sequence._candidates(snapshot([studio, live]), 'Song', 'Act'))

    def test_abba_review_names_both_plausible_identifications(self):
        items = [recording('other', "Kathy's Song (live)", 'Other artist'), recording('abba', 'SOS', 'ABBA')]
        with self.assertRaisesRegex(librarian.SourceReview, 'ABBA / SOS.*Other artist / Kathy'):
            librarian._recording_evidence(snapshot(items), 'SOS', 'ABBA', 'The Singles', True)

    def test_terminal_cover_opens_original_image_at_full_resolution(self):
        import mixie_review_display as display
        data = BytesIO()
        Image.new('RGB', (450, 430), (26, 114, 163)).save(data, format='PNG')
        text = display.picture(data.getvalue(), columns=36)
        self.assertEqual((36, 18), (len(text.plain.splitlines()[0]), len(text.plain.splitlines())))
        with patch.object(display.subprocess, 'Popen') as open_image:
            display.open_cover(data.getvalue())
        command = open_image.call_args.args[0]
        self.assertEqual('xdg-open', command[0])
        with Image.open(Path(command[1])) as cover:
            self.assertEqual((450, 430), cover.size)

