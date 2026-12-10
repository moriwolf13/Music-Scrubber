"""Presentation and UI safety regression: no music or provider requests."""
from __future__ import annotations

import importlib.util
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from mixie_gui_presentation import render_album, format_album_report
from rich.console import Console


def example():
    return {
        'album': 'Sex, Death & The Infinite Void',
        'tags': {'album_artist': 'Creeper', 'album': 'Sex, Death & The Infinite Void'},
        'state': 'needs_review', 'pass': 'PASS 2/4', 'stage': 'Checking editions 8/8',
        'reason': 'No complete, independently supported release mapping',
        'tracks': [{'id':'a', 'filename':'Annabelle.flac', 'state':'candidate_match',
                    'tags':{'title':'Annabelle', 'artist':'Creeper', 'genre':'Indie'},
                    'changes':[{'field':'genre','old':'Indie','new':'Punk Rock','status':'proposed'}]},
                   {'id':'b','filename':'The Crown of Life.flac', 'state':'needs_review',
                    'tags': {'title':'The Crown of Life', 'artist':'Creeper'}, 'changes':[]}],
        'lines':['Needs review: Sex, Death & The Infinite Void'],
    }


class SingleStreamPresentationTests(unittest.TestCase):
    def test_expanded_card_has_no_duplicate_album_heading(self):
        buf=io.StringIO()
        out=Console(file=buf, width=100, force_terminal=True, color_system='truecolor')
        for part in render_album(example(), include_heading=False):
            out.print(part)
        result=buf.getvalue()
        self.assertIn('ALBUM METADATA', result)
        self.assertIn('TRACK INSPECTION', result)
        self.assertIn('Annabelle', result)
        self.assertIn('Punk Rock', result)
        self.assertIn('NEEDS REVIEW', result)
        self.assertNotIn('M.I.X.I.E. / ACTIVE ALBUM', result)
        self.assertNotIn('[SOURCE]', result)

    def test_album_copy_retains_proposals_and_original_tags(self):
        text = format_album_report(example())
        self.assertIn('Indie → Punk Rock', text)
        self.assertIn('PROPOSED', text)
        self.assertIn('STATUS  NEEDS REVIEW', text)

    def test_preliminary_match_does_not_promote_album(self):
        buf=io.StringIO()
        out=Console(file=buf,width=100,force_terminal=True,color_system='truecolor')
        for part in render_album(example(),include_heading=False):out.print(part)
        text=buf.getvalue()
        self.assertIn('MATCHED · PRELIM',text)
        self.assertIn('REVIEW NOTE',text)
        self.assertIn('\x1b[',text)


@unittest.skipUnless(importlib.util.find_spec('textual'), 'Textual is optional on non-GUI machines')
class TextualSingleStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_timeline_card_collapse_copy_and_review_handoff(self):
        from mixie_gui import MixieGUI, Reviews
        from textual.widgets import Button, Static
        from textual.containers import Horizontal
        from mixie_events import album_snapshot
        app=MixieGUI()
        async with app.run_test(size=(130,65)) as pilot:
            self.assertIsNotNone(app.query_one('#timeline'))
            self.assertEqual(0,len(app.query('#activity')))
            self.assertEqual(0,len(app.query('#album-details')))
            app.active_operation='ingest'
            app._consume_line('Checking and staging Inbox...\n')
            app._consume_line('Checking and staging Inbox complete\n')
            head=app.query_one('#prep-lines', Static)
            self.assertIn('COMPLETE',str(head.render()))
            snapshot=album_snapshot({'album':'Example','tracks':[
                {'path':'/tmp/one.flac','title':['One'],'artist':['A'],'album':['Example'],'album_artist':['A']}]})
            app._consume_event({'v':1,'type':'album_start',**snapshot})
            await pilot.pause()
            self.assertEqual(1,len(app.query('.album-card')))
            app._consume_event({'v':1,'type':'track_status',
                                'id':snapshot['tracks'][0]['id'],'state':'candidate_match'})
            app._consume_event({'v':1,'type':'album_result',
                                'album_id':snapshot['album_id'],'status':'needs_review','reason':'Unknown edition'})
            await pilot.pause()
            self.assertFalse(app.query_one('#album-body-1', Static).display)
            await pilot.click('#album-toggle-1')
            self.assertTrue(app.query_one('#album-body-1', Static).display)
            self.assertEqual(snapshot['album_id'],app._shown_album_id)
            with patch('mixie_gui.pending_reviews', return_value=[{}]):
                app._finish_job(0)
                self.assertTrue(app.query_one('#review-actions', Horizontal).display)
                # Changing a hidden horizontal bar to visible is a layout
                # mutation. Textual's click coordinates are only reliable
                # after the next layout/paint tick (especially on SteamOS).
                await pilot.pause()
                target = app.query_one('#review-now', Button)
                self.assertGreater(target.region.width, 0)
                self.assertGreater(target.region.height, 0)
                self.assertLess(target.region.y + target.region.height, 65)
                await pilot.click('#review-now')
                await pilot.pause()
                self.assertIsInstance(app.screen, Reviews)


if __name__=='__main__': unittest.main()
