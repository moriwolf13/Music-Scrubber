"""Live album, phase and track progress for the native Auto-Ingest screen."""
import base64
from time import monotonic
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from gui.progress import BackupProgress, clock, tint
from PySide6.QtWidgets import QHeaderView, QProgressBar, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget
from gui.widgets import Cover, box, button, label


class Ingest(QWidget):
    def __init__(self, desk):
        super().__init__()
        self.desk = desk
        layout = QVBoxLayout(self)
        top, line = box(True)
        line.addWidget(label('Auto-Ingest', 'title'))
        line.addStretch()
        self.start = button('Scan inbox && staging', lambda:desk.command('ingest'), 'primary')
        line.addWidget(self.start)
        layout.addWidget(top)
        panel, row = box(True,'panel',14)
        self.cover = Cover(148)
        row.addWidget(self.cover)
        info, col = box()
        self.album = label('Ready to scan', 'title', True)
        self.byline = label('', 'sub', True)
        self.phase = label('Scan your inbox and staged albums.')
        self.detail = label('', 'muted', True)
        self.activity = label('','muted')
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        for widget in (self.album,self.byline,self.phase,self.meter,self.detail,self.activity):
            col.addWidget(widget)
        row.addWidget(info,1)
        layout.addWidget(panel)
        self.backup = BackupProgress()
        layout.addWidget(self.backup)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Album / track','Status','Tag changes / details'])
        self.tree.header().setSectionResizeMode(0,QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(0,365)
        self.tree.setColumnWidth(1,150)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(False)
        layout.addWidget(self.tree,1)
        self.overall = label('', 'sub')
        self.totalbar = QProgressBar()
        self.totalbar.setObjectName("overallProgress")
        self.totalbar.setTextVisible(False)
        layout.addWidget(self.overall)
        layout.addWidget(self.totalbar)
        footer, line = box(True, 'footer',7)
        line.addWidget(button('Copy full run',desk.copy_run))
        line.addWidget(button('View transcript',desk.show_run))
        line.addStretch()
        line.addWidget(button('Open review',lambda:desk.navigate('Review'),'secondary'))
        layout.addWidget(footer)
        self.reset()

    def reset(self):
        self.backup.reset()
        self.timer.stop()
        self.started = self.last_event = None
        self.activity.hide()
        self.meter.show()
        self.tree.clear()
        self.rows = {}
        self.photos = {}
        self.by_album = {}
        self.backup_album = None
        self.cover.show()
        self.retest_summary = ''
        self.problems = False
        self.in_backup = False
        self.notes = {}
        tint(self.phase,'accent')
        self.albums, self.tracks, self.done = {}, {}, set()
        self.total, self.current, self.summary = 0, None, ''
        self.retry_label = ''
        self.cover.set_art(None)
        self.byline.clear()
        self.detail.clear()
        self.meter.setRange(0,1)
        self.meter.setValue(0)
        self.totalbar.setRange(0,1)
        self.totalbar.setValue(0)
        self.overall.setText('')

    def tick(self):
        if self.started is None:
            return
        now = monotonic()
        self.activity.setText(f'Elapsed {clock(now-self.started)}   ·   Last scanner activity {int(now-self.last_event)}s ago')

    def step(self, text, index=None, total=None):
        self.last_event = monotonic()
        if self.started is None:
            self.started = self.last_event
            self.activity.show()
            self.timer.start()
        self.tick()
        self.phase.setText(text)
        if total:
            self.meter.setRange(0,total)
            self.meter.setValue(max(0,index or 0))
            self.detail.setText(f'{index or 0} / {total}')
        else:
            self.meter.setRange(0,0)
            self.detail.clear()

    def paint(self, item, text, tone):
        item.setText(1,text)
        item.setForeground(1,QColor(self.desk.colors[tone]))

    def reviewed(self, row):
        key = row.get('event_id')
        if key in self.albums:
            node = self.albums[key]
            self.paint(node, 'Verified & archived', 'success')
            node.setText(2, 'Album backup verified in Review.')
            for track in self.rows.get(key, {}).values():
                self.paint(track, 'Verified', 'success')

    def backup_event(self, ev):
        if not self.in_backup:
            self.timer.stop()
            self.activity.hide()
            self.tracks = {}
            self.current = None
            self.cover.hide()
            self.meter.hide()
            self.detail.clear()
            self.in_backup = True
        album = ev.get('album') or ''
        self.album.setText(album or 'Finalizing library backups')
        if self.backup_album != album:
            self.backup_album = album
            keys = [k for k,node in self.albums.items() if node.text(0)==album]
            key = keys[0] if len(keys)==1 else None
            data = self.photos.get(key)
            self.cover.setVisible(bool(data))
            if data:
                self.cover.set_art(data)
            self.byline.setText(self.by_album.get(key,''))
        self.phase.setText('Preparing retest' if 'retest' in album.lower() else 'Verifying library backup')
        self.backup.update_event({**ev,'album':''})


    def ingest_event(self, ev):
        kind = ev.get('type')
        self.last_event = monotonic()
        if kind == 'run_workload':
            self.total = ev.get('total',0)
        elif kind == 'provider_retry':
            key = ev['album_id']
            self.current = None
            self.retry_label = f"Retrying online verification {ev['index']} / {ev['total']}"
            self.overall.setText(self.retry_label)
            if key in self.albums:
                self.paint(self.albums[key], 'Retrying provider', 'accent')
                self.albums[key].setText(2, '')
        elif kind == 'album_start':
            key = ev['album_id']
            if key in self.done:
                return
            changed = self.current != key
            self.current = key
            if key not in self.albums:
                node = QTreeWidgetItem(self.tree,[ev['album'],'',''])
                self.albums[key] = node
                self.rows[key] = {}
                self.paint(node,'Scanning','accent')
            node = self.albums[key]
            self.tracks = self.rows[key]
            for track in ev.get('tracks',[]):
                if track['id'] in self.tracks:
                    continue
                tags = track.get('tags') or {}
                child = QTreeWidgetItem(node,[track['filename'],'',tags.get('artist') or ''])
                self.paint(child,'Waiting','muted')
                self.tracks[track['id']] = child
            if changed:
                node.setExpanded(True)
                self.tree.scrollToItem(node)
                self.album.setText(ev['album'])
                self.step('Reading album')
            tags = ev.get('tags') or {}
            self.byline.setText('   /   '.join(str(v) for v in (tags.get('album_artist'),
                f"{ev.get('track_count',0)} tracks",tags.get('date'),tags.get('genre')) if v))
            self.by_album[key] = self.byline.text()
            if ev.get('cover_preview'):
                self.photos[key] = base64.b64decode(ev['cover_preview'])
            if changed or ev.get('cover_preview'):
                self.cover.set_art(self.photos.get(key))
        elif kind in ('backup_start','backup_album','backup_progress'):
            self.backup_event(ev)
        elif kind in ('stage','pass','file_progress','verify_progress','track_status') and not self.in_backup:
            name = ev.get('label') or ev.get('phase') or ('Verifying tracks' if kind=='verify_progress' else 'Scanning')
            if ev.get('filename'):
                name += ' · ' + ev['filename']
            self.step(name,ev.get('index'),ev.get('total'))
            item = self.tracks.get(ev.get('id'))
            if item is None and ev.get('filename'):
                item = next((i for i in self.tracks.values() if i.text(0)==ev['filename']),None)
            if item is not None:
                state = ev.get('state') or ('Verifying' if kind=='verify_progress' else ev.get('phase') or 'Scanning')
                text,color = {'candidate_match':('Candidate matched','accent'),'awaiting_context':('Checking album','gold'),
                              'error':('Error','error')}.get(state,(state.replace('_',' ').capitalize(),'accent'))
                self.paint(item,text,color)
                if ev.get('reason'):
                    item.setText(2,str(ev['reason']))
        elif kind == 'tag_changes':
            for change in ev.get('changes') or []:
                if (ev.get('status') == 'library_verified' and change.get('field') == 'album'
                        and change.get('new') and len(self.tracks) == 1 and self.current in self.albums):
                    self.albums[self.current].setText(0, change['new'])
                    self.album.setText(change['new'])
                item = self.tracks.get(change.get('id'))
                if item is not None:
                    note = f"{change.get('field','Tag')} · {change.get('old','')} → {change.get('new','')}"
                    if note not in self.notes.setdefault((self.current,change['id']),set()):
                        item.setText(2,(item.text(2)+'   '+note).strip())
                        self.notes[(self.current,change['id'])].add(note)
        elif kind == 'provider' and ev.get('waiting') and not self.in_backup:
            self.step('Looking up ' + str(ev.get('name') or 'release information'))
        elif kind == 'album_result':
            key = ev.get('album_id')
            if key in self.albums:
                node = self.albums[key]
                status = ev.get('status','')
                title,tone = {'already_imported':('Previously verified','success'),
                    'previously_archived':('Already archived','success'),
                    'completed':('Verified & archived','success'),'archived':('Verified & archived','success'),
                    'library_verified':('Library verified · checking backup','warning'),'needs_review':('Needs review','warning'),
                    'provider_deferred':('Retry queued','gold'),
                    'provider_unavailable':('Awaiting provider','warning'),
                    'awaiting_apply':('Ready to verify','gold'),'error':('Error','error'),
                    'archive_pending':('Library verified · backup pending','warning'),'cleanup_pending':('Cleanup pending','warning')
                    }.get(status,(status.replace('_',' ').capitalize(),'warning'))
                self.paint(node,title,tone)
                node.setText(2,str(ev.get('reason') or ''))
                for item in self.rows.get(key,{}).values():
                    if tone=='success':
                        self.paint(item,'Previously verified' if status=='already_imported' else 'Verified','success')
                    elif item.text(1)=='Waiting':
                        self.paint(item,title,tone)
                node.setExpanded(False)
                if status != 'provider_deferred':
                    self.done.add(key)
                if self.total and len(self.done)>=self.total and not self.in_backup:
                    self.backup_event({})
        elif kind == 'run_summary':
            self.problems = bool(ev.get('errors') or ev.get('provider_waiting'))
            self.summary = (f"{ev.get('newly_archived',0)} verified   ·   {ev.get('needs_review',0)} in review"
                            f"   ·   {ev.get('errors',0)} errors")
            if ev.get('provider_retried'):
                self.summary += f"   ·   {ev.get('provider_recovered',0)}/{ev['provider_retried']} retries verified"
            if ev.get('provider_waiting'):
                self.summary += f"   ·   {ev['provider_waiting']} awaiting provider"
            self.overall.setText(self.summary)
        elif kind == 'retest_summary':
            self.problems |= bool(ev['counts'].get('Unaccounted') or ev['counts'].get('Failed verification'))
            self.retest_summary = '   ·   '.join(f'{n} {s.lower()}' for s,n in ev['counts'].items())
            self.overall.setText(self.retest_summary)
        if kind == 'album_result':
            self.retry_label = ''
        if kind in ('run_workload','album_result','album_start') and self.total:
            self.totalbar.setRange(0,self.total)
            self.totalbar.setValue(len(self.done))
            self.overall.setText(self.retry_label or f'{len(self.done)} / {self.total} albums processed')

    def finish(self, error):
        self.timer.stop()
        self.activity.hide()
        self.backup.finish()
        self.album.setText('Run interrupted' if error else 'Run complete')
        self.phase.setText('Scan interrupted' if error else 'Finished with issues' if self.problems else 'Scan complete')
        tint(self.phase,'error' if error or self.problems else 'success')
        self.meter.setRange(0,1)
        self.meter.setValue(0 if error else 1)
        self.detail.setText(error or self.retest_summary or self.summary)

