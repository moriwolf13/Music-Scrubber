"""Native, album-first Deck review. Fields remain labelled while editing."""
import asyncio
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Collapsible, Footer, Header, Input, Select, Static

import mixie_review_display as display


class Reviews(Screen):
    CSS = """
    Reviews { background: #10121b; }
    #direct-form { height: 1fr; padding: 0 1; }
    #review-nav { height: auto; padding: 0 1; background: #191827; }
    #review-nav Button { min-width: 8; width: 1fr; }
    .desk-row { height: auto; }
    .desk-row > Button { min-width: 10; width: 1fr; }
    #album-top { height: auto; margin-top: 1; }
    #art-area { width: 30%; max-width: 41; min-width: 16; height: auto; padding-right: 1; }
    #open-cover { width: 100%; min-width: 8; }
    #cover-swatch { height: auto; min-height: 4; color: #b09dd2; }
    #cover-label, .source-tag { height: auto; max-height: 2; color: #acacbe; }
    .desk-grid { grid-size: 2; grid-columns: 1fr 1fr; grid-gutter: 0 1; grid-rows: auto; height: auto; }
    .desk-cell { height: auto; min-width: 8; }
    .desk-cell Input { height: 1; border: none; background: #232735; padding: 0 1; }
    .desk-cell Input:focus { background: #34374b; }
    .desk-cell Label, .desk-label { color: #9ff3ee; height: 1; }
    #desk-name { color: #71efe3; text-style: bold; height: auto; }
    #desk-reason, #desk-choice, #desk-notice { color: #ffcd78; height: auto; }
    #desk-notice { max-height: 3; padding: 0 1; }
    #review-source-table, #native-tags { height: auto; }
    #track-tools, #version-row, #remap-row { height: auto; }
    #version-row Select, #remap-row Select { width: 1fr; }
    #version-row Button, #remap-row Button { min-width: 11; }
    #direct-form Select { margin: 0; }
    """
    def __init__(self):
        super().__init__()
        self.rows=[]
        self.active=None
        self.path=None
        self.model=None
        self.edits={}
        self.loaded={}
        self.working=False
        self.loading=False
        self.approval_token = None

    def cell(self, key,label):
        with Vertical(classes='desk-cell'):
            yield Static(label,classes='desk-label',markup=False)
            yield Input(id='tag-'+key, placeholder=label)
            yield Static('',id='source-'+key,classes='source-tag',markup=False)

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id='direct-form'):
            yield Select([],prompt='Select an album to review',id='review-album',compact=True)
            yield Static('Album review',id='desk-name',markup=False)
            yield Static('',id='desk-reason',markup=False)
            yield Button('Check duplicate files', id='group-copies', compact=True)
            yield Button('Recheck library file', id='recheck-file', compact=True)
            with Horizontal(id='album-top'):
                with Vertical(id='art-area'):
                    yield Static('',id='cover-swatch',markup=False)
                    yield Static('',id='cover-label',markup=False)
                    yield Button('Open cover', id='open-cover', compact=True)
                with Grid(classes='desk-grid'):
                    for key,label in display.ALBUM:
                        yield from self.cell(key,label)
            with Collapsible(title='Choose release or cover',id='release-box',collapsed=True):
                yield Select([],prompt='Candidate release',id='edition-select',compact=True)
                yield Input(placeholder='MusicBrainz release ID or URL',id='edition-id')
                yield Button('Use release tags',id='edition-choose',compact=True)
                with Horizontal(id='remap-row'):
                    yield Select([],prompt='Map current track to a release slot',id='edition-target',compact=True)
                    yield Button('Map track',id='edition-map',compact=True)
                yield Input(placeholder='Path to cover image',id='cover-file')
                yield Button('Use this cover',id='cover-use',compact=True)
            yield Static('Track review',classes='desk-label')
            yield Select([],prompt='Choose a staged track',id='review-track',compact=True)
            yield Static('',id='desk-choice',markup=False)
            with Horizontal(classes='desk-row',id='track-tools'):
                yield Button('Play staged track',id='play-selected',compact=True)
                yield Button('Next flagged',id='next-flagged',compact=True)
            with Horizontal(id='version-row'):
                yield Select([],prompt='Choose recording or keep file tags',id='version-select',compact=True)
                yield Button('Use choice',id='version-use',compact=True)
            with Grid(classes='desk-grid'):
                for key,label in display.TRACK:
                    yield from self.cell(key,label)
            with Collapsible(title='All tags · on file / will save',id='tag-details',collapsed=True):
                yield Static('',id='review-source-table',markup=False)
                yield Button('Show native file tags',id='show-native',compact=True)
                yield Static('',id='native-tags',markup=False)
            yield Button('More review options',id='desk-advanced',compact=True)
        yield Static('',id='desk-notice',markup=False)
        with Horizontal(id='review-nav'):
            yield Button('Decide later',id='defer-choice',compact=True)
            yield Button('Preview',id='desk-preview',compact=True)
            yield Button('Apply & verify album',id='desk-apply',variant='primary',compact=True)
            yield Button('Back',id='desk-back',compact=True)
        yield Footer()

    def form_state(self):
        return tuple(widget.value for widget in self.query('Input, Select'))

    def disarm(self):
        if self.approval_token is not None:
            self.note()
        self.approval_token = None
        self.box('desk-apply').label = 'Apply & verify album'

    def current(self):
        return self.active

    def box(self,id):
        return self.query_one('#'+id)

    def note(self,text=''):
        self.box('desk-notice').update(text)

    async def on_mount(self):
        await self.reload_queue()

    async def reload_queue(self):
        from mixie_gui import pending_reviews
        rows = await asyncio.to_thread(pending_reviews, include_reviewed=True)
        self.rows = [r for r in rows if r.get('album') and r.get('tracks')]
        picker=self.box('review-album')
        old=self.active
        self.active=None
        self.model=None
        self.loaded={}
        self.edits={}
        options=[(Text(str(r['album'])+' · '+str(len(r['tracks']))+' tracks'+
                  (' · approved' if r.get('review_status')=='reviewed' else '')),i) for i,r in enumerate(self.rows)]
        picker.set_options(options)
        if self.rows:
            index=next((i for i,r in enumerate(self.rows) if old and old['tracks']==r['tracks']),0)
            picker.value=index
            await self.load_album(self.rows[index])
        else:
            self.box('group-copies').display = False
            self.box('recheck-file').display = False
            self.box('desk-name').update('Review queue empty')
            self.box('desk-reason').update('')
            for id in ('album-top','release-box','review-track','track-tools','version-row','desk-choice','tag-details','desk-advanced'):
                self.box(id).display=False
            for widget in self.query('.desk-grid'):
                widget.display=False
            self.box('desk-apply').disabled=True

    async def action_for(self,action,field=None,scope=None,value=None,confirmation=None,token=None):
        from mixie_gui import review_action
        return await asyncio.to_thread(review_action,self.active,action,field,scope,value,confirmation,token)

    async def load_album(self,issue,preferred=None):
        self.loading=True
        self.disarm()
        self.box('recheck-file').display = bool(issue.get('has_file_check'))
        self.active=issue
        self.model=None
        self.edits={}
        self.loaded={}
        try:
            model,_=await self.action_for('console-view')
            self.model=model
            self.box('group-copies').display = bool(model.get('collisions'))
            self.reset_group = False
            self.box('group-copies').label = 'Check duplicate files'
            self.box('desk-name').update(str(model['album']['album'] or issue['album'])+'  /  '+str(model['album']['album_artist']))
            self.draw_cover()
            self.box('open-cover').disabled = not model.get('cover_data')
            self.box('cover-label').update(model['cover_name'])
            self.box('edition-select').set_options([(Text(l),v) for l,v in model['editions']])
            self.box('edition-target').set_options([(Text(l),v) for l,v in model['slots']])
            self.box('remap-row').display=bool(model['chosen'])
            with self.box('edition-id').prevent(Input.Changed):
                self.box('edition-id').value=''
            self.box('cover-file').value=''
            self.path=preferred if preferred in model['tracks'] else next(iter(self.flags()),next(iter(model['tracks']),None))
            self.render_fields()
        except (OSError,ValueError,RuntimeError) as error:
            self.note(str(error))
        finally:
            self.loading=False

    def draw_cover(self):
        if self.model:
            width = max(12, min(40, self.box('art-area').content_size.width or self.size.width // 4))
            self.box('cover-swatch').update(display.picture(self.model.get('cover_data'), width))

    async def on_click(self, event):
        if getattr(event.widget, 'id', None) == 'cover-swatch' and self.model and self.model.get('cover_data'):
            try:
                await asyncio.to_thread(display.open_cover, self.model['cover_data'])
            except (OSError, ValueError) as exc:
                self.note(str(exc))

    def on_resize(self, event):
        if self.model:
            self.call_after_refresh(self.draw_cover)

    def flags(self):
        return [p for p,item in self.model['tracks'].items() if item['reason'] and not item['resolved']
                and ((self.model['chosen'] and p not in self.model['mapped']) or (p,'title') not in self.edits)]

    def read_fields(self):
        if not self.model or not self.path:
            return
        for (path,key),shown in self.loaded.items():
            field=self.box('tag-'+key)
            if not field.disabled and field.value.strip()!=shown:
                self.edits[path,key]=field.value.strip()
        self.update_table()

    def render_fields(self):
        m,p=self.model,self.path
        if not p:
            return
        self.loaded={}
        flags=self.flags()
        originally = sum(bool(item['reason']) for item in m['tracks'].values())
        if originally:
            status = f'{originally} flagged during scan · {len(flags)} remaining'
        else:
            status = self.active.get('reason') or 'Check album tags'
        conflicts = m.get('collisions') or []
        if conflicts:
            first = conflicts[0]
            status += f" · Track {first['number']} shared by " + ' and '.join(Path(p).name for p in first['paths'])
        self.box('desk-reason').update(status)
        opts=[]
        for path,info in m['tracks'].items():
            number=self.edits.get((path,'track_number'),info['values']['track_number'])
            title=self.edits.get((path,'title'),info['values']['title'])
            opts.append((Text(f"{number or '?'}  {title or Path(path).name}"+('   ◆ Review' if path in flags else '')),path))
        picker=self.box('review-track')
        with picker.prevent(Select.Changed):
            picker.set_options(opts)
            picker.value=p
        for group,fields,values,source in ((None,display.ALBUM,m['album'],m['originals']),
                                             (p,display.TRACK,m['tracks'][p]['values'],m['source'][p])):
            for key,label in fields:
                shown=str(self.edits.get((group,key),values.get(key,'')))
                self.loaded[group,key]=shown
                field=self.box('tag-'+key)
                with field.prevent(Input.Changed):
                    field.value=shown
                field.disabled = (key=='disc_number' and self.discs()=='1') or (key in ('track_total','disc_total') and bool(m['chosen']))
                field.placeholder='Omitted · single disc' if key=='disc_number' and field.disabled else label
                on_file=source.get(key) or 'Missing'
                prior = self.box('source-'+key)
                single = key == 'disc_total' and shown == '1'
                prior.update('Single disc · disc tags omitted' if single else 'On file · ' + on_file)
                prior.display = single or (shown != (source.get(key) or '') and not field.disabled)
        info=m['tracks'][p]
        self.box('desk-choice').update(info['reason'] if p in flags else 'Decision saved' if info['reason'] else '')
        choices=[(Text('Keep displayed title and artist'),0)]
        choices.extend((Text(t+' / '+a),i) for i,(t,a) in enumerate(info['choices'],1))
        picker = self.box('version-select')
        with picker.prevent(Select.Changed):
            picker.set_options(choices)
            picker.value = 0
        self.box('version-row').display=bool(info['reason']) and not bool(m['chosen'])
        self.box('next-flagged').disabled=not flags
        self.box('native-tags').update('')
        self.update_table()

    def discs(self):
        return self.edits.get((None,'disc_total'),self.model['album']['disc_total'])

    def update_table(self):
        if not self.path or not self.model:
            return
        from rich.table import Table
        rows=Table(box=None,padding=(0,1),expand=True)
        for label in ('Tag','On file','Will save'):
            rows.add_column(label,overflow='fold')
        for owner,fields in ((None,display.ALBUM),(self.path,display.TRACK)):
            for key,label in fields:
                before=self.model['source'][self.path][key]
                value=self.box('tag-'+key).value.strip()
                if key in ('disc_total','disc_number') and self.box('tag-disc_total').value.strip()=='1':
                    value='Omitted'
                elif key=='genre' and not value:
                    value='Unknown'
                rows.add_row(Text(label),Text(before or 'Missing'),Text(value or 'Missing',style='cyan'))
        self.box('review-source-table').update(rows)

    def on_input_changed(self,event):
        if not self.loading and self.approval_token and self.form_state() != self.confirmed_fields:
            self.disarm()
        if not self.loading and self.model and self.path and event.input.id.startswith('tag-'):
            if event.input.id=='tag-disc_total':
                single=event.value.strip()=='1'
                self.box('tag-disc_number').disabled=single
                self.box('tag-disc_number').placeholder='Omitted · single disc' if single else 'Disc number'
            key = event.input.id.removeprefix('tag-')
            source = self.model['originals'] if key in dict(display.ALBUM) else self.model['source'][self.path]
            before = source.get(key) or ''
            single = key == 'disc_total' and event.value.strip() == '1'
            prior = self.box('source-'+key)
            prior.update('Single disc · disc tags omitted' if single else 'On file · ' + (before or 'Missing'))
            prior.display = single or (event.value.strip() != before and not event.input.disabled)
            self.update_table()

    async def save_form(self):
        self.read_fields()
        if self.edits:
            changes=[]
            for (p,key),v in self.edits.items():
                if key=='track_total' and self.discs()!='1':
                    key='per_disc_totals'
                if key=='disc_total' and v:
                    changes.append((None,'disc_layout','single' if v=='1' else 'multiple'))
                if key=='genre' and not v:
                    v=None
                changes.append((p,key,v))
            await self.action_for('form-edit',value=changes)
            await self.load_album(self.active,self.path)

    async def on_select_changed(self,event):
        if self.loading or self.working or not isinstance(event.value,(int,str)):
            return
        if self.approval_token and self.form_state() != self.confirmed_fields:
            self.disarm()
        if event.select.id=='review-album' and isinstance(event.value,int) and event.value<len(self.rows):
            selected=self.rows[event.value]
            if selected!=self.active:
                try:
                    await self.save_form()
                except (ValueError,OSError,RuntimeError) as exc:
                    self.note(str(exc))
                    with event.select.prevent(Select.Changed):
                        event.select.value=self.rows.index(self.active)
                    return
                self.note()
                await self.load_album(selected)
        elif event.select.id=='review-track' and self.model and event.value in self.model['tracks'] and event.value!=self.path:
            self.read_fields()
            self.path=event.value
            self.render_fields()

    async def on_button_pressed(self,event):
        from mixie_gui import AdvancedReviews
        button=event.button.id
        if self.working or self.loading:
            return
        self.working=True
        if button != 'desk-apply':
            self.disarm()
        try:
            if button in ('desk-back','defer-choice'):
                await self.save_form()
                n=self.box('review-album').value
                if button=='defer-choice' and isinstance(n,int) and n+1<len(self.rows):
                    self.box('review-album').value=n+1
                else:
                    self.app.pop_screen()
                return
            if not self.model:
                return
            self.read_fields()
            if button == 'group-copies':
                if self.model.get('reset_draft') and not self.reset_group:
                    self.reset_group = True
                    self.box('group-copies').label = 'Confirm regroup?'
                    self.note('Grouping confirmed copies reopens the release mapping. Individual tag edits carry over.')
                    return
                await self.save_form()
                result,_ = await self.action_for('group-copies')
                self.app.record_review(self.active['album'], 'Checked duplicate files', result)
                await self.reload_queue()
                self.note(result)
            elif button == 'recheck-file':
                await self.save_form()
                self.note('Rechecking the selected library file…')
                result, _ = await self.action_for('recheck-file')
                await self.reload_queue()
                self.note(result)
                self.app.refresh_review_count()
            elif button == 'open-cover':
                await asyncio.to_thread(display.open_cover, self.model.get('cover_data'))
            elif button=='next-flagged':
                paths=list(self.model['tracks']); i=paths.index(self.path)
                self.path=next((p for p in paths[i+1:]+paths[:i+1] if p in self.flags()),self.path)
                self.render_fields()
            elif button=='version-use':
                n=self.box('version-select').value
                if not isinstance(n,int):return
                title,artist=(self.box('tag-title').value,self.box('tag-artist').value) if n==0 else self.model['tracks'][self.path]['choices'][n-1]
                self.edits[self.path,'title']=title
                self.edits[self.path,'artist']=artist
                self.render_fields()
            elif button in ('play-selected','show-native'):
                output,_=await self.action_for('play-selected' if button=='play-selected' else 'native-tags',scope=self.path)
                (self.note if button=='play-selected' else self.box('native-tags').update)(output)
            elif button in ('edition-choose','edition-map','cover-use','desk-advanced'):
                await self.save_form()
                if button=='desk-advanced':
                    self.app.push_screen(AdvancedReviews(self.active),lambda _:self.call_after_refresh(self.reload_queue))
                    return
                if button=='cover-use':
                    value=self.box('cover-file').value.strip()
                    if not value: raise ValueError('Enter a cover image path.')
                    result,_=await self.action_for('edit-choice',field='cover',value=value)
                elif button=='edition-map':
                    pos=self.box('edition-target').value
                    if not isinstance(pos,tuple):raise ValueError('Choose a slot for the selected track.')
                    result,_=await self.action_for(button,scope=self.path,value=(self.model['chosen'],pos))
                else:
                    value=self.box('edition-id').value.strip() or self.box('edition-select').value
                    if not isinstance(value,str):raise ValueError('Choose a release or enter its ID.')
                    result,_=await self.action_for(button,value=value)
                await self.load_album(self.active,self.path)
                self.note(result.splitlines()[0])
            elif button in ('desk-preview','desk-apply'):
                if self.flags():
                    self.path=self.flags()[0];self.render_fields()
                    if self.model['chosen'] and self.path not in self.model['mapped']:
                        self.box('release-box').collapsed = False
                        raise ValueError('Select the matching release track for '+Path(self.path).name+'.')
                    raise ValueError('Choose the recording or keep the displayed tags for '+Path(self.path).name+'.')
                if (button == 'desk-apply' and self.approval_token and not self.edits
                        and self.form_state() == self.confirmed_fields):
                    token = self.approval_token
                    self.approval_token = None
                    apply_button = self.box('desk-apply')
                    apply_button.label = 'Verifying…'
                    apply_button.disabled = True
                    try:
                        result, _ = await self.action_for('confirm-apply', token=token)
                        self.app.record_review(self.active['album'], 'Apply & verify', result)
                        await self.reload_queue()
                        self.note(result)
                        self.app.refresh_review_count()
                    finally:
                        self.disarm()
                        apply_button.disabled = not self.rows
                    return
                await self.save_form()
                preview,token=await self.action_for('preview-choice')
                if button=='desk-preview':
                    self.box('tag-details').collapsed=False
                    self.note('Preview verified. Select a song to inspect its output tags.')
                else:
                    self.approval_token = token
                    self.confirmed_fields = self.form_state()
                    self.box('desk-apply').label = 'Confirm?'
                    self.note('Confirm to apply these edits and verify this album.')
        except (OSError,ValueError,RuntimeError,TypeError,KeyError) as exc:
            self.note(str(exc))
            if self.active:
                self.app.record_review(self.active['album'], button, str(exc), self.path)
        finally:
            self.working=False

