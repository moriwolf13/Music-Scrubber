from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
import shutil
from unittest.mock import patch

from mutagen import File
from mutagen.flac import Picture, FLAC
from mutagen.id3 import APIC
from PIL import Image
import lookup
import mixie
import mixie_archive_layout as layout
import mixie_artwork as art
import mixie_finalizer as finalizer
import mixie_partial_folders as folders
import mixie_review_questions as questions
import sort
import tag
from support import WorkspaceCase, make_audio
import test_album_delivery_policy as delivery
import test_review_resolution as saved


def cover(color):
    buf = BytesIO()
    Image.new('RGB',(48,48),color).save(buf,'PNG')
    return buf.getvalue()


class ArtworkPolicy(WorkspaceCase):
    def test_id3_ambiguous_originals_and_back_with_same_description(self):
        for suffix in ('.flac','.mp3','.wav','.aiff'):
            path = make_audio(self.stage/('track'+suffix))
            handle = File(path)
            pic = Picture() if suffix == '.flac' else APIC(encoding=3)
            pic.type,pic.desc,pic.data,pic.mime = 4,'MIXIE Front Cover',cover('pink'),'image/png'
            if suffix == '.flac':
                handle.add_picture(pic)
            else:
                handle.tags.add(pic)
            handle.save()
            initial = art.picture_inventory(File(path))
            import tempfile
            with tempfile.TemporaryDirectory(prefix='.mixie-work-', dir=self.script.parent) as tmp:
                target = Path(tmp)/path.name
                shutil.copy2(path,target)
                selected={'mime':'image/png','data':cover('green')}
                self.assertTrue(tag.preserve_or_fill_cover(path,target,tmp,selected))
                self.assertEqual(2,len(art.pictures(File(target))))
                self.assertEqual(initial,art.picture_inventory(File(path)))
                kept = Path(tmp)/('second'+suffix)
                shutil.copy2(target,kept)
                self.assertFalse(tag.preserve_or_fill_cover(target,kept,tmp,{'mime':'image/png','data':cover('blue')}))
                self.assertEqual(target.read_bytes(),kept.read_bytes())

    def test_different_track_covers_need_no_network_or_approval_when_every_file_has_one(self):
        rows = []
        for n,color in enumerate(('red','blue')):
            p=make_audio(self.stage/f'file{n}.flac')
            f=FLAC(p)
            pic=Picture()
            pic.type,pic.mime,pic.data = 3,'image/png',cover(color)
            f.add_picture(pic)
            f.save()
            rows.append({'path':p})
        with patch.object(mixie,'album_asset_root',return_value=None):
            self.assertEqual(cover('red'),mixie.select_album_art({'tracks':rows},[])['data'])
        rows.append({'path':make_audio(self.stage/'empty.flac')})
        self.assertEqual((None,['empty.flac']),art.local_cover({'tracks':rows},None))

    def test_count_search_uses_two_disc_layout_without_discarding_unknowns(self):
        from uuid import UUID
        a,b,c=[str(UUID(int=i)) for i in (1,2,3)]
        def row(r,sizes):
            return {'id':r,'track-count':sum(sizes),'medium-count':len(sizes),'medium-list':[
                {'position':i,'track-count':n} for i,n in enumerate(sizes,1)]}
        with patch.object(lookup,'_musicbrainz_call',return_value={'release-list':[row(a,[38]),row(c,[21,17])]}):
            ids,small = lookup.filter_release_ids_by_audio_track_count([a,b,c],38,minimum_only=True,disc_counts=(21,17))
            self.assertEqual(([c,b,a],[]),(ids,small))


class LaterPurchases(delivery._ProviderCase):
    identify = delivery.AlbumDeliveryTests.identify
    named = delivery.AlbumDeliveryTests.named
    release = delivery.AlbumDeliveryTests.release
    song = delivery.AlbumDeliveryTests.song
    ingest = delivery.AlbumDeliveryTests.ingest

    def setUp(self):
        super().setUp()
        self.names,self.alternatives={}, {'empty':[]}
        self.log=StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        self.cover={'mime':'image/png','data':cover('purple')}
        layout.activate(self.backup)

    def add(self,n):
        self.song('purchase'+str(n),f'song{n}.flac','Album','Singer',f'Song {n}','empty',f'{n}/3')

    def test_source_partial_grows_then_completes_with_historical_zips_and_receipts(self):
        self.add(1)
        self.ingest()
        old=self.library/'Singer'/'Album (Incomplete, 1 of 3)'
        self.assertTrue(old.is_dir(),self.log.getvalue())
        first,=old.glob('*.flac')
        first_bytes=first.read_bytes()
        pinned={p:p.read_bytes() for p in self.backup.rglob('*.zip')}
        issue=next(iter(finalizer._state()['finalized'].values()))
        claim={'import_name':issue['import_name'],'tracks':issue['tracks']}
        self.add(2)
        sort.sort_inbox()
        album,=tag.group_staged_albums().values()
        plan=mixie.preview_album(album,'OFFLINE',auto_mode=True)
        mixie.test_album_plan(plan,album,auto=True,preserve_staged_backup=False)
        self.assertTrue(old.exists())
        self.assertFalse((self.script/'.mixie_state/album-folders').exists())
        self.ingest()
        target=old.with_name('Album (Incomplete, 2 of 3)')
        self.assertFalse(old.exists(),self.log.getvalue())
        self.assertEqual(first_bytes,(target/first.name).read_bytes())
        self.assertEqual(2,len(list(target.glob('*.flac'))))
        self.assertTrue(finalizer.is_album_finalized(mixie,claim))
        self.add(3)
        self.ingest()
        self.assertFalse(target.exists())
        target=old.with_name('Album')
        self.assertEqual(first_bytes,(target/first.name).read_bytes())
        self.assertEqual(target/first.name,folders.live_path(first))
        self.assertTrue(finalizer.is_album_finalized(mixie,claim))
        self.assertEqual(3,len(list(target.glob('*.flac'))),self.log.getvalue())
        for p,content in pinned.items():
            self.assertEqual(content,p.read_bytes())
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        self.assertEqual([],mixie.load_review_queue())
        state=sort.file_manifest(self.backup)
        self.ingest()
        self.assertEqual(state,sort.file_manifest(self.backup))
        self.assertIn('3 of 3 tracks',self.log.getvalue())

    def test_published_purchase_recovers_before_its_receipt_and_rejects_foreign_files(self):
        self.add(1)
        self.ingest()
        for n in (2,3):
            self.add(n)
            sort.sort_inbox()
            album,=tag.group_staged_albums().values()
            plan=mixie.preview_album(album,'OFFLINE',auto_mode=True)
            receipt=mixie.test_album_plan(plan,album,commit=True,auto=True,preserve_staged_backup=False)
            # Simulate process loss after file publication but before receipt persistence.
            target=Path(next(iter(receipt.input_map.values()))['destination']).parent
            extra=target/'unclaimed.txt'
            extra.write_bytes(b'owner file')
            with self.assertRaisesRegex(ValueError,'unverified file'):
                mixie.test_album_plan(plan,album,auto=True,preserve_staged_backup=False)
            extra.unlink()
            pins=sort.file_manifest(target)
            self.ingest()
            self.assertEqual(pins,sort.file_manifest(target))
            self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
            self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])

    def test_interrupted_directory_rename_resumes_without_changing_files(self):
        old=self.library/'Singer'/'Name (Incomplete, 1 of 3)'
        old.mkdir(parents=True)
        (old/'owner-file').write_bytes(b'known')
        target=old.with_name('Name')
        snap=sort.file_manifest(old)
        with patch.object(folders.ctypes,'CDLL',return_value=object()), self.assertRaisesRegex(ValueError,'no-replace'):
            folders.adopt(old,target,snap)
        self.assertEqual(old,folders.live_path(old))
        folders.adopt(old,target,snap)
        self.assertEqual(target/'owner-file',folders.live_path(old/'owner-file'))
        folders.adopt(old,target,snap)
        self.assertEqual(snap,sort.file_manifest(target))

    def test_ambiguous_missing_cover_answer_imports_then_archives_both_track_images(self):
        from mixie_gui import review_action
        for n,color in enumerate(('red','blue',None),1):
            path=self.song('package',f'song{n}.flac','Pictures','Singer',f'Song {n}','empty',f'{n}/3',cover=False)
            if color:
                pic=Picture()
                pic.type,pic.mime,pic.data=3,'image/png',cover(color)
                h=FLAC(path)
                h.add_picture(pic)
                h.save()
        sort.sort_inbox()
        group,=tag.group_staged_albums().values()
        issue=mixie._album_issue(group)
        issue.update(reason='Choose a front cover for one track missing one.',source_fingerprint=mixie.review_fingerprint(issue))
        mixie.save_review_queue([issue])
        q,_=review_action(issue,'get-question',None,None,None,None,None)
        self.assertEqual('cover',q['kind'])
        self.assertEqual(2,len(q['options']))
        self.assertIn('song3',q['evidence'])
        with self.assertRaisesRegex(ValueError,'changed'):
            review_action(issue,'answer-question',None,None,0,None,'wrong-token')
        with patch.object(questions.subprocess,'Popen') as opened:
            review_action(issue,'question-cover',None,None,1,None,q['token'])
            self.assertEqual('xdg-open',opened.call_args.args[0][0])
        review_action(issue,'answer-question',None,None,1,None,q['token'])
        import mixie_workstation as native
        result, _ = native.review_action(issue,'recheck-album',None,None,None,None,None)
        self.assertIn('verified and archived',result)
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        for n,color in [(1,'red'),(2,'blue'),(3,'blue')]:
            path,=(self.library/'Singer'/'Pictures').glob(f'{n:02}*.flac')
            self.assertEqual(cover(color),FLAC(path).pictures[0].data)
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])


class PurchaseQuestion(delivery._ProviderCase):
    named=saved.DistinctPurchaseTests.named
    identify=saved.DistinctPurchaseTests.identify
    song=saved.DistinctPurchaseTests.song
    release=saved.DistinctPurchaseTests.release
    stage_queue=saved.DistinctPurchaseTests.stage_queue
    setup_purchase=saved.DistinctPurchaseTests.setup_purchase

    def setUp(self):
        super().setUp()
        self.names,self.alternatives={},{}
        self.cover={'data':cover('purple'),'mime':'image/png'}
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def test_both_auditions_and_keep_choice_are_bound_to_the_two_files(self):
        from mixie_gui import review_action
        group,source,target,args=self.setup_purchase()
        issue,=mixie.load_review_queue()
        issue['reason']='Dramophone: decoded audio differs. Both copies retained.'
        mixie.save_review_queue([issue])
        q,_=review_action(issue,'get-question',None,None,None,None,None)
        self.assertEqual('purchase',q['kind'])
        with patch.object(questions.subprocess,'Popen') as opened:
            for action in ('question-play','question-library'):
                review_action(issue,action,None,None,None,None,q['token'])
            self.assertEqual([Path(m['path']) for m in q['media']], [Path(call.args[0][1]) for call in opened.call_args_list])
        prior=sort.file_checksum(target)
        h=FLAC(target)
        h['owner_note']='A deliberate library edit'
        h.save()
        with self.assertRaisesRegex(ValueError,'changed'):
            review_action(issue,'answer-question',None,None,0,None,q['token'])
        revised,_=review_action(issue,'get-question',None,None,None,None,None)
        self.assertNotEqual(q['token'],revised['token'])
        result,_=review_action(issue,'answer-question',None,None,0,None,revised['token'])
        self.assertIn('Answer saved',result)
        self.assertTrue(questions.purchase.keep_library_choice(revised['record']))
        self.assertNotEqual(prior,sort.file_checksum(target))


class LibraryArtMerge(WorkspaceCase):
    def test_verified_same_stream_retains_library_pictures_and_corrects_credits(self):
        import mixie_library_merge as merge
        import tempfile
        for ext in ('.flac','.mp3'):
            path=make_audio(self.library/'Artist'/'Album'/('01 - Song'+ext),title='Store title',artist='Store Artist')
            art_bytes=cover('yellow')
            def picture(p,data):
                handle=File(p)
                pic=Picture() if ext == '.flac' else APIC(encoding=3)
                pic.type,pic.mime,pic.data,pic.desc=3,'image/png',data,'Original front'
                if ext == '.flac':
                    handle.add_picture(pic)
                else:
                    handle.tags.add(pic)
                handle.save()
            picture(path,art_bytes)
            prior=path.read_bytes()
            with tempfile.TemporaryDirectory(dir=self.script.parent,prefix='.mixie-work-') as tmp:
                src=Path(tmp)/path.name
                shutil.copyfile(path,src)
                handle=File(src)
                if ext=='.flac':
                    handle.clear_pictures()
                else:
                    handle.tags.delall('APIC')
                handle.save()
                picture(src,cover('green'))
                tag.replace_reviewed_text_on_copy(src,tmp,'artist','Canonical Artist')
                repair=merge.prepare_existing_cover_merge(src,path,tmp,protected=lambda p:False)
                self.assertEqual(prior,path.read_bytes())
                self.assertEqual(art_bytes,art.pictures(File(repair['source']))[0].data)
                plan=[{'source':str(src),'destination':str(path)}]
                opts={'purchase_repairs':{str(path):repair}}
                merge.commit_verified_audio_plan(plan,[path],preview=True,**opts)
                self.assertEqual(prior,path.read_bytes())
                result=merge.commit_verified_audio_plan(plan,[path],**opts)
                self.assertEqual(('Canonical Artist',),tag.read_track_metadata(path)['artist'])
                self.assertEqual(art_bytes,art.pictures(File(path))[0].data)
                result.rollback()
                self.assertEqual(prior,path.read_bytes())
