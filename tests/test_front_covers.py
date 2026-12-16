"""Exercise folder art and old retest layouts with generated images."""
from io import BytesIO
from pathlib import Path
import shutil

from PIL import Image, ImageDraw
from mutagen.flac import FLAC, Picture

import mixie
import mixie_artwork as art
import mixie_finalizer as final
import mixie_library_merge as merge
import sort
from ingest.publish import _existing_front
from test_staged_completion import StagedFixture


def cover(size=600, quality=95, *, png=False, label=False):
    picture = Image.new('RGB', (size, size), '#343239')
    draw = ImageDraw.Draw(picture)
    draw.ellipse((size//4, size//4, 3*size//4, 3*size//4), fill='#d39e83')
    if label:
        draw.rectangle((0, 0, size//20, size//20), fill='white')
    out = BytesIO()
    picture.save(out, format='PNG' if png else 'JPEG', quality=quality)
    return out.getvalue()


class FrontCovers(StagedFixture):
    def asset(self, name, data):
        path = self.stage / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
        return dict(path=path, relative_path=name, album='Sky', album_artist='Band')

    def test_equivalent_fronts_do_not_consume_booklet_art_or_an_approved_choice(self):
        original = cover()
        selected = art._usable(original, 'chosen')
        better = cover(900, png=True)
        front = self.asset('Sky Extras/Original Artwork/Cover.PNG', better)
        extras = [self.asset('Back.jpg', original), self.asset('booklet/cover.jpg', original),
                  self.asset('front.jpg', cover(label=True)), self.asset('folder.jpg', b'invalid')]
        assets = [front, self.asset('cover.jpg', original), *extras]
        winner, kept = art.consolidate_fronts(selected, assets)
        self.assertEqual(better, winner['data'])
        self.assertCountEqual(extras, kept)
        self.assertEqual(selected, art.consolidate_fronts(selected, assets, locked=True)[0])

    def test_larger_file_metadata_does_not_beat_finer_jpeg_compression(self):
        good, lower = cover(600, 96), cover(600, 78)
        asset = self.asset('Cover.jpg', lower + b' ' * 10000)
        winner, kept = art.consolidate_fronts(art._usable(good, 'selected'), [asset])
        self.assertEqual(kept, [])
        self.assertEqual(winner['data'], good)

    def test_different_extra_with_same_name_keeps_both_and_reuses_the_new_name(self):
        original = self.library/'Band/Sky/Sky Extras/Original Artwork/Cover.jpg'
        original.parent.mkdir(parents=True)
        original.write_bytes(cover())
        new = cover(label=True)
        asset = self.asset('Sky Extras/Sky Extras/Original Artwork/cover.jpg', new)
        entry, = sort.plan_album_assets([asset], self.stage)
        dest = Path(entry['destination'])
        self.assertEqual(original.parent, dest.parent)
        self.assertNotEqual(original.name.casefold(), dest.name.casefold())
        dest.write_bytes(new)
        self.assertEqual([entry], sort.plan_album_assets([asset], self.stage))
        self.assertEqual(cover(), original.read_bytes())

    def test_existing_image_alias_is_resolved_by_content_and_keeps_real_spelling(self):
        original = self.library/'Band/Sky/Sky Extras/Original Artwork/Cover.jpg'
        original.parent.mkdir(parents=True)
        original.write_bytes(cover())
        asset = self.asset('Sky Extras/Original Artwork/cover.jpg', cover(300, 82))
        entry, = sort.plan_album_assets([asset], self.stage)
        self.assertEqual(original, Path(entry['destination']))

    def test_unprotected_upgrade_uses_verified_rollback_and_respects_later_receipts(self):
        existing = self.library/'Band/Sky/Cover.jpg'
        existing.parent.mkdir(parents=True)
        low = cover(300, 82)
        existing.write_bytes(low)
        assets = [self.asset('cover.jpg', cover())]
        before = _existing_front(assets, existing.parent, self.stage, lambda p: False)
        entry, = sort.plan_album_assets(assets, self.stage)
        entry['cover_upgrade_from'] = before
        with self.assertRaises(ValueError):
            merge.commit_verified_audio_plan([entry], [], protected={str(existing): {before.hex()}})
        self.assertEqual(low, existing.read_bytes())
        change = merge.commit_verified_audio_plan([entry], [])
        self.assertEqual([str(existing)], change.upgraded)
        self.assertEqual(cover(), existing.read_bytes())
        change.rollback()
        self.assertEqual(low, existing.read_bytes())

    def test_protected_cover_and_distinct_alternative_are_both_accounted_for(self):
        existing = self.library/'Band/Sky/cover.jpg'
        existing.parent.mkdir(parents=True)
        old = cover(label=True)
        existing.write_bytes(old)
        assets = [self.asset('cover.jpg', cover())]
        self.assertIsNone(_existing_front(assets, existing.parent, self.stage, lambda p: True))
        primary, extra = sort.plan_album_assets(assets, self.stage)
        self.assertEqual(existing, Path(primary['destination']))
        self.assertEqual(old, Path(primary['source']).read_bytes())
        self.assertEqual(cover(), Path(extra['source']).read_bytes())
        self.assertEqual(existing.parent/'Sky Extras/Original Artwork/cover.jpg', Path(extra['destination']))

    def test_higher_quality_embedded_front_is_kept_with_its_original_bytes(self):
        path = self.song('Drop', 'Song.flac', 'Sky', 'Band', 'Song', 'own', cover=False)
        image = Picture()
        image.type, image.mime, image.data = 3, 'image/jpeg', cover()
        track = FLAC(path)
        track.add_picture(image)
        track.save()
        (path.parent/'cover.jpg').write_bytes(cover(300, 80))
        selected, missing = art.local_cover({'tracks': [{'path': path}]}, path.parent)
        self.assertFalse(missing)
        self.assertEqual(image.data, selected['data'])

    def test_verified_album_publishes_one_best_front_and_keeps_distinct_images_on_repeat(self):
        self.release('r', 'Sky', 'Band', ['Sun', 'Moon'])
        for n, title in enumerate(('Sun', 'Moon'), 1):
            self.song('Drop', title+'.flac', 'Sky', 'Band', title, f'r-{n}', f'{n}/2', cover=False)
        folder = self.inbox/'Drop'
        originals = folder/'Sky Extras/Original Artwork'
        originals.mkdir(parents=True)
        (folder/'cover.jpg').write_bytes(cover(300, 82))
        (originals/'Cover.jpg').write_bytes(cover())
        (originals/'back.jpg').write_bytes(cover(label=True))
        (folder/'booklet.pdf').write_bytes(b'booklet')
        self.ingest()
        album = self.library/'Band/Sky'
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        before = sort.file_manifest(album)
        self.assertEqual(cover(), (album/'cover.jpg').read_bytes())
        self.assertEqual(cover(label=True), (album/'Sky Extras/Original Artwork/back.jpg').read_bytes())
        self.assertEqual(b'booklet', (album/'Sky Extras/booklet.pdf').read_bytes())
        self.assertEqual(5, len(before))
        receipt, = final._state()['finalized'].values()
        final._validate_archives(receipt)
        shutil.copytree(album, self.inbox/'Repeat')
        for path in (self.inbox/'Repeat').glob('*.flac'):
            self.tokens[path.name] = 'r-' + FLAC(path)['tracknumber'][0].split('/')[0].lstrip('0')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        self.assertEqual(before, sort.file_manifest(album))
        self.assertFalse(list(self.inbox.rglob('*.flac')))
        self.assertEqual(1, len(list((self.backup/'Library').rglob('*.zip'))))
