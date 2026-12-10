"""Exercise FLAC review and backup with synthetic releases and optional local catalog replays."""
from contextlib import redirect_stdout
from copy import deepcopy
import gzip
import hashlib
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
from unittest import SkipTest
from unittest.mock import patch
import zipfile

from mutagen.flac import FLAC, Picture
import audio
import lookup
import mixie
import mixie_artwork as gallery
import mixie_review_questions as questions
import mixie_album_purchase as purchase
import mixie_archive_layout as layout
import mixie_delivery_context as context
import review
import sort
import tag
from support import WorkspaceCase, make_audio, make_cover


def snapshot():
    path = Path(__file__).with_name('fixtures')/'deck_queue_tracks_20261124.json.gz'
    if not path.is_file():
        raise SkipTest('Optional local Deck replay data is unavailable.')
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        return json.load(stream)


def captured_audit(path, row):
    fp = {'duration':row['duration'], 'fingerprint':'offline-test-placeholder'}
    matches = [{'score':score, 'recordings':[{'id':rid}]} for rid,score in row['scores'].items()]
    assessment = audio.assess_recording_candidates(fp, row['scores'], row['records'],
                                                  complete=row['complete'], errors=row['errors'])
    return {'path':path, 'status':row['status'], 'details':assessment['details'] if row['status']=='preliminary_match' else None,
            'reason':assessment['reason'], 'assessment':assessment, 'evidence':{
                'fingerprint':fp, 'matches':matches, 'recordings':row['records'], 'candidates':row['scores'],
                'complete':row['complete'], 'lookup_state':row['state'], 'errors':row['errors'], 'hydration_skips':[]}}


def tracklist(release):
    result = lookup.ReleaseTracklist()
    result.complete = release['tracklist_complete']
    result.extend(deepcopy(release['tracks']))
    return result


def synthetic_catalog():
    """A two-disc edition with made-up titles, identifiers and distinct track lengths."""
    from test_identification import recording, release_track
    artist, album, edition = 'Fixture Ensemble', 'Signal Studies', 'example-edition'
    sources, printed, matched = [], [], {}
    for disc, total in enumerate((9, 8), 1):
        for number in range(1, total + 1):
            title = f'Study {disc}.{number:02d}'
            filename = title + '.flac'
            rid = f'study-{disc}-{number}'
            duration = 110 + 4 * len(sources)
            details = recording(rid, title, duration * 1000, releases=[edition], artist=artist)
            details['release-list'][0].update(title=album, status='Official', **{'track-count':17})
            slot = release_track(rid, str(number), str(disc), title)
            slot.update(length=duration * 1000, artist=artist)
            printed.append(slot)
            matched[json.dumps([disc, number])] = filename
            tags = dict(album=[album], album_artist=[artist], artist=[artist], title=[title],
                        track_number=[str(number)], track_total=[str(total)], disc_number=[str(disc)],
                        disc_total=['2'], date=['2020'], genre=['Electronic'])
            sources.append(dict(file=filename, tags=tags, duration=duration, scores={rid:0.99},
                                records={rid:details}, status='preliminary_match', complete=True,
                                errors=[], state='complete'))
    metadata = dict(release_id=edition, album=album, album_artist=artist, status='Official',
                    release_type='Album', country='US', date='2020', original_release_date='2020',
                    release_group_id='example-group')
    ref = dict(release_id=edition, metadata=metadata, tracks=printed, tracklist_complete=True,
               matched=matched, missing=[], review=[], errors=[], reasons=[], status='complete')
    return dict(releases={edition:ref}, tracks=sources)


class SavedQueueTests(WorkspaceCase):
    def replay(self, name, *, heard=False, case=None):
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        if case is None:
            case = snapshot()[name]
        rows = {t['file']:t for t in case['tracks']}
        refs = case['releases']
        folder = self.inbox/'Purchase'
        template = make_audio(self.root/'blank.flac')
        folder.mkdir()
        cover = make_cover()
        (folder/'cover.png').write_bytes(cover['data'])
        expected_pictures = {}
        mixed = len(rows) in (17,38)
        from io import BytesIO
        from PIL import Image
        out = BytesIO()
        Image.new('RGB',(40,32),'orange').save(out,format='PNG')
        alternate = out.getvalue()
        if mixed:
            (folder/'front.png').write_bytes(cover['data'])
        for n,(filename,row) in enumerate(rows.items()):
            path = folder/filename
            shutil.copyfile(template, path)
            h = FLAC(path)
            for key, values in row['tags'].items():
                if values:
                    h[key.replace('_','')] = values
            if not mixed or n % 5:
                picture = Picture()
                picture.type = 3 if n % 4 or not mixed else 0
                picture.mime, picture.data, picture.desc = cover['mime'], alternate if mixed and n%2 else cover['data'], filename
                h.add_picture(picture)
                if mixed and n % 7 == 1:
                    second = Picture(picture.write())
                    second.desc, second.data = 'Alternate cover', alternate
                    h.add_picture(second)
            if mixed:
                booklet = Picture()
                booklet.type, booklet.mime, booklet.data, booklet.desc = 4, 'image/png', alternate, 'Back scan'
                h.add_picture(booklet)
            h.save()
            expected_pictures[filename] = ([p.write() for p in h.pictures], bool(gallery.cover_frames(h.pictures)))
        if heard:
            for disc in (1,2):
                cue = [f'TITLE "{name}"', 'PERFORMER "ABBA"']
                for filename,t in sorted(case['cues'].items(), key=lambda item:item[1]['number']):
                    if t['disc'] == disc:
                        cue.extend([f'FILE "{filename}" WAVE', f'  TRACK {t["number"]:02d} AUDIO',
                                    f'    TITLE "{t["title"]}"'])
                sheet = folder/'Extras'/f'CD {disc}'/'disc.cue'
                sheet.parent.mkdir(parents=True)
                sheet.write_text('\n'.join(cue)+'\n',encoding='utf-8')
        sort.sort_inbox()
        group, = tag.group_staged_albums().values()
        files = {Path(t['path']).name: Path(t['path']).resolve() for t in group['tracks']}
        self.assertEqual(set(rows), set(files))
        # Responses and admitted recording scores are replayed, including incomplete hydration.
        def audits(paths, *args, **kwargs):
            return [captured_audit(p, rows[p.name]) for p in paths]
        def evaluation(audits, rid, **kwargs):
            r = refs[rid]
            return {'release_id':rid, 'status':r['status'], 'reasons':r['reasons'], 'tracklist':tracklist(r),
                    'matched':{tuple(json.loads(k)):files[v] for k,v in r['matched'].items()},
                    'missing':[t for t in r['tracks'] if [t['disc'],t['number']] in r['missing']],
                    'review':[files[f] for f in r['review']], 'errors':r['errors']}
        nominations = list(refs)
        if heard:
            extras = ['unrelated-edition-'+str(i) for i in range(1444)]
            related = ['other-pressing-'+str(i) for i in range(43)]
            nominations += extras + related
            original_audits = audits
            def audits(paths, *args, **kwargs):
                results = original_audits(paths, *args, **kwargs)
                first = next(a for a in results if a.get('details') and a['path'].name != 'No Doubt About It.flac')
                record = first['details']
                record['release-list'] = list(record.get('release-list', ())) + [
                    {'id':rid,'title':'Other album','status':'Official','track-count':12} for rid in extras] + [
                    {'id':rid,'title':name,'status':'Official','track-count':38} for rid in related]
                return results
        for obj, key, callback in (
                (audio, 'audit_tracks', audits), (lookup,'discover_release_candidates', lambda *a, **kw:nominations),
                (lookup, 'evaluate_release_candidate', evaluation), (lookup, 'get_release_metadata',lambda rid:deepcopy(refs[rid]['metadata'])),
                (lookup, 'get_release_tracklist',lambda rid:tracklist(refs[rid])),
                (lookup, 'find_exact_album_releases',lambda *a,**kw:[]), (mixie,'_nominate_named_album_releases',lambda *a,**kw:[]),
                (lookup, 'get_recording_details',lambda rid:next(deepcopy(row['records'][rid]) for row in rows.values() if rid in row['records'])),
                (lookup, 'get_recording_work_relations',lambda rid:[]), (mixie,'_catalog_genre_hint',lambda *a,**kw:None)):
            self.stack.enter_context(patch.object(obj,key,side_effect=callback))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_VERBOSE':'1','MIXIE_GUI_REVIEW':'1'}))
        if heard:
            issue = mixie._album_issue(group)
            issue['source_fingerprint'] = mixie.review_fingerprint(issue)
            chosen = files['No Doubt About It.flac']
            raw = captured_audit(chosen, rows[chosen.name])
            raw['path'] = chosen.relative_to(self.stage).as_posix()
            issue['reason'] = 'The supplied cue and fingerprint identify different songs.'
            issue['details'] = {'kind':'release_audit', 'tracks':[raw], 'reason':issue['reason']}
            mixie.save_review_queue([issue])
            q = questions.question(mixie, issue)
            self.assertEqual('listen',q['kind'])
            self.assertEqual(['No Doubt About It','When You Danced With Me (hold for correction)'],
                             [o['label'] for o in q['options']])
            questions.respond(mixie,issue,q['token'],'choose',0)
            with patch.object(sys,'argv',['mixie.py','--confirm-cue-track',name,chosen.name,sort.file_checksum(chosen).hex(),
                                          'No Doubt About It','When You Danced With Me']):
                mixie.main()
        before = sort.file_manifest(folder)
        plan = mixie.preview_album(group,'OFFLINE',auto_mode=True)
        receipt = mixie.test_album_plan(plan, group, auto=True, commit=True, preserve_staged_backup=False)
        if mixed:
            for rel, entry in receipt.input_map.items():
                initial, covered = expected_pictures[Path(rel).name]
                final = FLAC(entry['destination']).pictures
                if covered:
                    self.assertEqual(initial, [p.write() for p in final])
                else:
                    self.assertEqual(initial, [p.write() for p in final if p.type != 3])
                    self.assertEqual([cover['data']], [p.data for p in final if p.type == 3])
            issue = mixie._album_issue(group)
            mixie.record_library_only_import(issue,receipt)
            import mixie_finalizer as finalizer
            layout.activate(self.backup)
            count, problems = finalizer.finish_verified_albums(mixie, tag.group_staged_albums(), allow_source_cleanup=False)
            self.assertEqual((1, []), (count, problems))
            self.assertTrue(finalizer.is_album_finalized(mixie,issue))
            self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        self.assertEqual(before, sort.file_manifest(folder))
        imported = sorted(self.library.rglob('*.flac'))
        self.assertEqual(len(rows), len(imported))
        self.assertTrue(all(FLAC(p).pictures for p in imported))
        return plan, {FLAC(p)['title'][0]:FLAC(p) for p in imported}

    def test_synthetic_two_disc_release_preserves_album_art_and_verifies_backup(self):
        case = synthetic_catalog()
        plan, music = self.replay('Signal Studies', case=case)
        self.assertEqual(17, len(music))
        for title, tags in music.items():
            disc, number = title.split()[-1].split('.')
            self.assertEqual(int(disc), int(tags['discnumber'][0].split('/')[0]))
            self.assertEqual(int(number), int(tags['tracknumber'][0].split('/')[0]))
            self.assertEqual(['Fixture Ensemble'], tags['albumartist'])
        self.assertEqual(17, len(plan['matched']))

    def test_abba_complete_38_tracks_and_listening_decision(self):
        plan,music = self.replay('The Singles (The First Fifty Years)', heard=True)
        self.assertTrue(plan['source_confidence']['whole_delivery_timing'])
        self.assertLessEqual(plan['catalog_search']['evaluated'],3)
        self.assertGreaterEqual(plan['catalog_search']['discovered'],1490)
        track=music['No Doubt About It']
        self.assertEqual(['ABBA'], track['artist'])
        self.assertEqual((2,17),tuple(int(track[k][0].split('/')[0]) for k in ('discnumber','tracknumber')))
        self.assertNotIn('musicbrainz_trackid',track)
        self.assertEqual(38,len(music))

    def test_will_wood_2023_edit_writes_named_recordings(self):
        plan,music = self.replay('The Normal Album (2023 Edit)')
        self.assertTrue(plan['source_confidence']['whole_delivery_timing'])
        self.assertIn('Suburbia Overture', music)
        self.assertIn('Outliars & Hyppocrates', music)
        self.assertIn('Love Me Normally (2018 mix)', music)

    def test_caravan_palace_11_song_standard(self):
        plan,music = self.replay('<I°_°I>')
        self.assertTrue(plan['source_confidence']['whole_delivery_timing'])
        self.assertEqual(['Caravan Palace'],music['Lone Digger']['artist'])
        self.assertIn('Aftermath',music)

    def test_will_wood_17_song_digital_bonus(self):
        plan,music = self.replay('"In case I make it,"')
        self.assertTrue(plan['source_confidence']['whole_delivery_timing'])
        bonus, = [t for t in music.values() if t['title'][0].endswith('(Single)')]
        self.assertEqual(17,int(bonus['tracknumber'][0].split('/')[0]))
        self.assertNotIn('musicbrainz_trackid',bonus)
        self.assertEqual(17,len(music))

    def test_samurai_replaces_guest_credit_on_official_single(self):
        plan,music=self.replay("Chippin' in")
        track,=music.values()
        self.assertEqual(['SAMURAI'],track['artist'])
        self.assertEqual(['SAMURAI'],track['albumartist'])
        self.assertEqual(['Chippin’ In (Single)'],track['album'])

    def test_hawaii_vocal_album_purchase(self):
        plan,music=self.replay('Hawaii: Part II')
        track=music['Murders']
        self.assertEqual(['ミラクルミュージカル'],track['artist'])
        self.assertEqual(5,int(track['tracknumber'][0].split('/')[0]))
        self.assertEqual({11},tag.get_track_totals(tag.read_track_metadata(track.filename)))

    def test_ta_dah_partial_position(self):
        plan,music=self.replay('Ta-Dah')
        track,=music.values()
        self.assertEqual(3,int(track['tracknumber'][0].split('/')[0]))
        self.assertEqual({12},tag.get_track_totals(tag.read_track_metadata(track.filename)))

    def single(self, name):
        plan,music=self.replay(name)
        track,=music.values()
        self.assertEqual(1,int(track['tracknumber'][0].split('/')[0]))
        self.assertEqual({1},tag.get_track_totals(tag.read_track_metadata(track.filename)))

    def test_charlies_inferno_repairs_malformed_number(self):
        self.single("Charlie's Inferno - Single")

    def test_touch_tone_repairs_malformed_number(self):
        self.single('Touch-Tone Telephone - Single')


class ReviewSafeguards(WorkspaceCase):
    def test_long_multitrack_explanations_survive_queue_and_terminal(self):
        paths = [self.track_path(f'Purchase/Song {i}.flac') for i in range(4)]
        problems = [(p, f'{p.stem}\tconflict with {i}: '+('competing performance ' * 53)) for i,p in enumerate(paths)]
        audits = [{'path':p, 'status':'needs_review','existing':{}} for p in paths]
        details = review.issue_details(audits, [], review.TrackReviewProblems(problems))
        self.assertLessEqual(len(details['reason']),512)
        self.assertNotIn('\t',details['reason'])
        self.assertEqual(4,len(details['tracks']))
        output = StringIO()
        with redirect_stdout(output):
            review.show_track_problems(json.loads(json.dumps(details)))
        for i,row in enumerate(details['tracks']):
            self.assertIn(f'conflict with {i}',row['review_reason'])
            self.assertIn('Song '+str(i)+'.flac',output.getvalue())
        with self.assertRaisesRegex(ValueError,'unsafe review reason'):
            review.issue_details(audits,[], 'x'*513)

    def test_synthetic_equally_timed_competing_recording_requires_review(self):
        case = synthetic_catalog()
        source = case['tracks'][0]
        slot = case['releases']['example-edition']['tracks'][0]
        path = self.stage / source['file']
        row = dict(source['tags'], path=path)
        record = source['records'][slot['recording_id']]
        source['records']['other'] = dict(record, id='other', title='Different performance (live)')
        source['scores']['other'] = 0.99
        with patch.object(lookup,'get_recording_work_relations',return_value=[]):
            data = context._audio(captured_audit(path,source))
            self.assertIsNotNone(data)
            self.assertIsNone(context._track_label(row,data,slot,(1,1),None,{}))

    def test_catalog_context_never_settles_an_equally_timed_unrelated_song_or_different_performance(self):
        case = snapshot()['The Normal Album (2023 Edit)']
        release = case['releases']['cf047445-bac7-40e5-835d-19e18463b7f0']
        r = next(t for t in case['tracks'] if t['file']=='Outliars & Hyppocrates.flac')
        p = self.stage/r['file']
        row = dict(r['tags'],path=p)
        track = next(t for t in release['tracks'] if t['title']=='Outliars & Hyppocrates')
        slot = tuple(int(track[k]) for k in ('disc','number'))
        for title, artist in [('Unrelated song','Will Wood'),('Outliars & Hyppocrates (live)','Will Wood'),
                              ('Outliars & Hyppocrates','Another Artist')]:
            a = deepcopy(r)
            competing = dict(a['records'][track['recording_id']],id='alternate', title=title,
                             length=str(round(a['duration']*1000)), **{'artist-credit-phrase':artist})
            a['records']['alternate'] = competing
            a['scores']['alternate'] = .99
            with patch.object(lookup,'get_recording_work_relations',return_value=[]):
                self.assertIsNone(context._track_label(row,context._audio(captured_audit(p,a)),track,slot,None,{}))

    def test_a_wrong_supplied_bonus_number_or_rounding_by_over_a_second_stays_unresolved(self):
        case = snapshot()['"In case I make it,"']
        r = next(t for t in case['tracks'] if '(Single)' in t['file'])
        release = case['releases']['6f0b63b3-5561-45cf-942c-6e8b2b49ac3d']
        t = release['tracks'][-1]
        p = self.stage/r['file']
        a = context._audio(captured_audit(p,r))
        for row,data in [(dict(r['tags'],track_number=['13']),a),
                         (r['tags'],(int(t['length'])/1000+1.15,*a[1:]))]:
            self.assertIsNone(context._track_label(dict(row,path=p),data,t,(1,17),None,{},[t['recording_id']]))

    def test_single_requires_the_correct_album_type_and_credited_performer(self):
        case = snapshot()["Chippin' in"]
        r, = case['tracks']
        ref = case['releases']['45333ab3-f314-4faa-b882-a01aae0a9311']
        row = dict(r['tags'],path=self.stage/r['file'])
        rid = ref['release_id']
        for kind, artist in [('Album','SAMURAI feat. Refused'),('Single','SAMURAI feat. Other'),('Single','Geek Music')]:
            album = {'album':"Chippin' in", 'tracks':[dict(row,artist=[artist])]}
            with patch.object(lookup,'get_release_metadata',return_value=dict(ref['metadata'],release_type=kind)), \
                 patch.object(lookup,'get_release_tracklist',return_value=tracklist(ref)):
                self.assertIsNone(context.purchased_track(album,captured_audit(row['path'],r),[rid]))


import test_edition_evidence as prior
from test_final_metadata_stabilization import _ProviderCase

class DistinctPurchaseTests(_ProviderCase):
    named,identify,release,song,ingest = (prior.EditionTests.named,prior.EditionTests.identify,prior.EditionTests.release,prior.EditionTests.song,prior.EditionTests.ingest)
    stage_queue = prior.EditionTests.stage_queue

    def setUp(self):
        super().setUp()
        self.names,self.alternatives,self.log = {},{},StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def setup_purchase(self):
        layout.activate(self.backup)
        names = [f'Song {n}' for n in range(1,15)]
        names[8]='Dramophone'
        self.release('standard','Panic','Caravan Palace',names)
        src = self.song('Store','Dramophone.flac','Panic','Caravan Palace','Dramophone','standard-9','9/14')
        directory = self.library/'Caravan Palace'/'Panic'
        directory.mkdir(parents=True)
        (directory/'cover.png').write_bytes(self.cover['data'])
        for n, title in enumerate(names,1):
            file = directory/f'{n:02d} - {title}.flac'
            if n==9:
                prior.encoded(file,prior.stereo_signal(6615))
                target = file
            else:
                shutil.copyfile(src,file)
            h=FLAC(file)
            h['title'],h['album'],h['artist'],h['albumartist']=title,'Panic','Caravan Palace','Caravan Palace'
            h['tracknumber'],h['tracktotal'],h['owner_note']=str(n),'14','keep my master'
            h.save()
        group=self.stage_queue()
        staged=Path(group['tracks'][0]['path']).resolve()
        args=['mixie.py','--keep-library-purchase','Panic',staged.name,sort.file_checksum(staged).hex(),
              target.relative_to(self.library).as_posix()]
        return group,src,target,args

    def test_distinct_audio_preserves_owned_album_and_archives_exact_purchase(self):
        group,src,target,args=self.setup_purchase()
        before = sort.file_manifest(target.parent)
        original = src.read_bytes()
        plan = mixie.preview_album(group,'OFFLINE',auto_mode=True)
        with self.assertRaisesRegex(ValueError,'decoded audio differs'):
            mixie.test_album_plan(plan,group,auto=True,preserve_staged_backup=False)
        with patch.object(sys,'argv',args[:4]+['f'*64]+args[5:]), self.assertRaisesRegex(ValueError,'SHA-256'):
            mixie.main()
        with patch.object(sys,'argv',args):
            mixie.main()
            mixie.main()
        self.assertEqual(1,len(list((self.script/'.mixie_state/purchase-choices').glob('*.json'))))
        result = mixie.retry_pending_albums(preview_only=True,album_names=['Panic'])
        self.assertEqual(1,result['verified'],self.log.getvalue())
        self.assertEqual(before,sort.file_manifest(target.parent))
        self.assertFalse(list(self.backup.rglob('*.zip')))
        issue, = mixie.load_review_queue()
        mixie.retry_pending_albums(selected_issue=issue,allow_source_cleanup=True)
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        self.assertEqual(before,sort.file_manifest(target.parent))
        self.assertFalse(src.exists(),self.log.getvalue())
        with zipfile.ZipFile(next((self.backup/'Originals').rglob('*.zip'))) as z:
            member, = [k for k in z.namelist() if k.endswith('/Dramophone.flac')]
            self.assertEqual(original,z.read(member))
        with zipfile.ZipFile(next((self.backup/'Library').rglob('*.zip'))) as z:
            member, = [k for k in z.namelist() if Path(k).name=='09 - Dramophone.flac']
            self.assertEqual(target.read_bytes(),z.read(member))
        state=json.loads(layout.ledger(self.backup).read_text())
        completed, = state['finalized'].values()
        imported, = completed['import_receipt']['input_map'].values()
        self.assertEqual('different_audio_owner_kept_library',imported['relationship'])
        self.assertEqual(hashlib.sha256(original).hexdigest(),imported['source_sha256'])
        self.assertEqual(before[target.name],imported['destination_sha256'])
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        archived=sort.file_manifest(self.backup)
        self.ingest()
        self.assertEqual(archived,sort.file_manifest(self.backup))

    def test_saved_choice_refuses_wrong_target_and_cannot_reauthorize_changed_owned_bytes(self):
        group,src,target,args=self.setup_purchase()
        with patch.object(sys,'argv',args[:-1]+[args[-1].replace('09 - Dramophone','01 - Song 1')]), self.assertRaisesRegex(ValueError,'slot'):
            mixie.main()
        with patch.object(sys,'argv',args):
            mixie.main()
            h=FLAC(target)
            h['owner_note']='changed since choice'
            h.save()
            with self.assertRaisesRegex(ValueError,'has changed'):
                mixie.main()
        before=sort.file_manifest(target.parent)
        plan=mixie.preview_album(group,'OFFLINE',auto_mode=True)
        with self.assertRaisesRegex(ValueError,'has changed'):
            mixie.test_album_plan(plan,group,auto=True,commit=True,preserve_staged_backup=False)
        self.assertEqual(before,sort.file_manifest(target.parent))
        self.assertTrue(src.is_file())
        self.assertEqual(1,len(mixie.load_review_queue()))
