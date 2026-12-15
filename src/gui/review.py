"""Native album editor with source-bound drafts and a live verification queue."""
import base64
import json
from pathlib import Path
from PySide6.QtCore import Qt, QSignalBlocker, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QProgressBar, QVBoxLayout, QWidget)

from PySide6.QtGui import QColor
from gui.progress import BackupProgress, tint
from reviewing.display import ALBUM, TRACK
from gui.widgets import Cover, box, button, dialog_text, label, scroll


class Review(QWidget):
    def __init__(self, desk):
        super().__init__()
        self.desk = desk
        self.rows = []
        self.row = None
        self.model = {}
        self.edits = {}
        self.fields = {}
        self.current = None
        self.token = None
        self.batch_signature = None
        self.batch_busy = False
        self.conflicts = {}
        self.last_problems = []
        layout = QVBoxLayout(self)
        header, line = box(True)
        self.scope = QComboBox()
        self.scope.setAccessibleName('Review list')
        self.scope.addItems(['Needs review', 'Apply All queue', 'Awaiting provider'])
        self.scope.activated.connect(self.select_scope)
        line.addWidget(self.scope)
        self.picker = QComboBox()
        self.picker.setMinimumContentsLength(26)
        self.picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.picker.setAccessibleName('Album review queue')
        self.picker.activated.connect(self.select_album)
        line.addWidget(self.picker,1)
        self.batch = button('Apply All (0)', self.verify_all, 'primary')
        self.batch.setToolTip('Apply and verify every album marked reviewed')
        self.batch.setEnabled(False)
        line.addWidget(self.batch)
        layout.addWidget(header)
        self.empty = label('Opening review queue…','muted',True)
        layout.addWidget(self.empty)
        self.retry_backup = button('Retry album backup', self.retry_selected_backup, 'primary')
        layout.addWidget(self.retry_backup)
        body, form = box()
        self.scroller = scroll(body)
        layout.addWidget(self.scroller,1)
        panel, section = box(False,'panel',12)
        form.addWidget(panel)
        titles, line = box(True)
        group, col = box()
        self.name = label('','title',True)
        self.artist = label('','sub')
        col.addWidget(self.name)
        col.addWidget(self.artist)
        line.addWidget(group,1)
        line.addWidget(button('Choose release',self.release_dialog,'secondary'))
        section.addWidget(titles)
        topline, line = box(True)
        coverbox, col = box()
        self.cover = Cover(180)
        self.cover_name = label('','muted')
        col.addWidget(self.cover)
        col.addWidget(self.cover_name)
        line.addWidget(coverbox)
        fields = QGridLayout()
        fields.setHorizontalSpacing(16)
        fields.setVerticalSpacing(5)
        for i, (key, title) in enumerate(ALBUM):
            self.add_field(fields, key, title, i//2, i%2, album=True)
        line.addLayout(fields,1)
        section.addWidget(topline)
        panel, section = box(False,'panel',12)
        form.addWidget(panel)
        selectors, line = box(True)
        line.addWidget(label('Track review','section'))
        self.track = QComboBox()
        self.track.setAccessibleName('Selected track')
        self.track.setMinimumContentsLength(14)
        self.track.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.track.activated.connect(self.select_track)
        line.addWidget(self.track,1)
        self.next = button('Next flagged ›', self.next_flagged)
        line.addWidget(self.next)
        section.addWidget(selectors)
        self.reason = label('','warning',True)
        section.addWidget(self.reason)
        self.options, opt = box(True)
        self.choices = QComboBox()
        self.choices.setMinimumContentsLength(12)
        self.choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        opt.addWidget(self.choices,1)
        opt.addWidget(button('Use choice',self.use_choice,'secondary'))
        opt.addWidget(button('Play track',lambda:self.action('play',track=self.current)))
        section.addWidget(self.options)
        fields = QGridLayout()
        for col, (key, title) in enumerate(TRACK):
            self.add_field(fields, key, title, 0, col, album=False)
        fields.setColumnStretch(0,3)
        fields.setColumnStretch(1,3)
        fields.setColumnStretch(2,1)
        fields.setColumnStretch(3,1)
        section.addLayout(fields)
        tools, line = box(True)
        line.addWidget(button('All file tags',self.show_tags,'secondary'))
        self.group = button('Check duplicate files',self.group_copies)
        line.addWidget(self.group)
        self.special = button('Resolve issue',self.resolve_special)
        line.addWidget(self.special)
        self.compare = button("Compare library copy",self.compare_files)
        line.addWidget(self.compare)
        line.addStretch()
        section.addWidget(tools)
        form.addStretch()
        self.backup = BackupProgress()
        layout.addWidget(self.backup)
        self.status = label('','message',True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        result_bar, line = box(True)
        line.addWidget(self.status,1)
        self.results = button('Batch details', self.show_batch_problems, 'secondary')
        self.results.hide()
        line.addWidget(self.results)
        layout.addWidget(result_bar)
        footer, line = box(True,'footer',7)
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        self.meter.setMaximumWidth(100)
        self.progress = label('','muted',True)
        line.addWidget(self.meter)
        line.addWidget(self.progress,1)
        self.save = button('Save edits',self.save_edits)
        self.ready = button('Mark reviewed && next',self.toggle_reviewed,'primary')
        self.ready.setAccessibleName('Mark reviewed and next')
        self.apply = button('Apply this album',self.verify,'secondary')
        for widget in (self.save,self.ready,self.apply):
            line.addWidget(widget)
        layout.addWidget(footer)
        self.show_empty(True)

    def add_field(self, grid, key, title, row, col, *, album):
        text = label(title)
        entry = QLineEdit()
        entry.setAccessibleName(title)
        text.setBuddy(entry)
        grid.addWidget(text,row*2,col)
        grid.addWidget(entry,row*2+1,col)
        self.fields[key] = entry
        entry.textEdited.connect(lambda value:self.edited(None if album else self.current,key,value))

    def show_empty(self, empty):
        self.retry_backup.hide()
        tint(self.empty,'muted')
        self.empty.setVisible(empty)
        self.scroller.setVisible(not empty)
        for item in (self.save,self.apply,self.ready,self.progress,self.meter):
            item.setVisible(not empty)

    def disarm(self):
        self.token = None
        self.batch_signature = None
        self.apply.setText('Apply this album')
        n = sum(row['ready'] for row in self.rows)
        self.batch.setText(f'Apply All ({n})')
        self.batch.setEnabled(bool(n) and not self.batch_busy)

    def load(self, preferred=None, track=None, notice=None):
        self.desk.job({'op':'queue'},lambda rows:self.populate(rows,preferred,track,notice))

    def select_scope(self, index):
        self.disarm()
        if self.edits:
            # Keep the current list on screen if saving the current draft fails.
            with QSignalBlocker(self.scope):
                self.scope.setCurrentIndex(self.scope_for(self.row))
            def switch():
                self.scope.setCurrentIndex(index)
                self.populate(self.rows)
            self.save_then(switch)
        else:
            self.populate(self.rows)

    @staticmethod
    def scope_for(row):
        return 2 if row.get('provider_waiting') else int(row['ready'])

    def populate(self, rows, preferred=None, track=None, notice=None, *, advance=False):
        old_index = max(0,self.picker.currentIndex())
        self.rows = rows
        self.disarm()
        n = sum(r['ready'] for r in rows)
        waiting = sum(self.scope_for(r) == 2 for r in rows)
        self.scope.setItemText(0, f'Needs review ({len(rows)-n-waiting})')
        self.scope.setItemText(1, f'Apply All queue ({n})')
        self.scope.setItemText(2, f'Awaiting provider ({waiting})')
        target = next((r for r in rows if preferred in (r['id'],r['folder'])), None)
        if target:
            self.scope.setCurrentIndex(self.scope_for(target))
        queued = self.scope.currentIndex() == 1
        visible = [r for r in rows if self.scope_for(r) == self.scope.currentIndex()]
        with QSignalBlocker(self.picker):
            self.picker.clear()
            for row in visible:
                prefix = ('Awaiting provider' if row.get('provider_waiting') else
                          'Cleanup pending' if row.get('cleanup') else 'Backup pending' if row['backup'] else 'Needs attention' if row['blocked']
                          else '✓ Reviewed' if row['ready'] else '1 choice' if row['choices']==1
                          else f"{row['choices']} choices" if row['choices'] else 'Review')
                self.picker.addItem(f"{prefix}   ·   {row['name']}", row['id'])
                tone = 'success' if row['ready'] else 'warning'
                self.picker.setItemData(self.picker.count()-1,QColor(self.desk.colors[tone]),Qt.ItemDataRole.ForegroundRole)
            index = visible.index(target) if target else min(old_index,len(visible)-1)
            self.picker.setCurrentIndex(index)
        self.show_empty(index<0)
        self.status.setText(notice or '')
        if index<0:
            self.row = None
            self.current = None
            self.model = {}
            self.edits.clear()
            self.backup.reset()
            if not rows:
                self.empty.setText('Review queue clear.')
            elif self.scope.currentIndex() == 2:
                self.empty.setText('No albums are waiting for online verification.')
            elif not queued and waiting and len(rows) == waiting + n:
                self.empty.setText('No manual decisions needed. See Awaiting provider for interrupted lookups.')
            elif queued:
                self.empty.setText('Your Apply All queue is empty. Mark an album reviewed to add it here.')
            else:
                self.empty.setText(f'All albums reviewed. Select Apply All to verify the {n} queued.')
                tint(self.empty,'success')
            return
        self.open_row(visible[index],track,notice,advance=advance and target is not None)

    def open_row(self, row, track=None, notice=None, *, advance=False):
        self.backup.reset()
        self.row = row
        self.current = None
        self.model = {}
        self.edits.clear()
        if row['backup']:
            self.show_empty(True)
            self.retry_backup.setText('Retry source cleanup' if row.get('cleanup') else 'Retry album backup')
            self.retry_backup.show()
            tint(self.empty,'warning')
            self.empty.setText(row['reason'] if row.get('cleanup') else 'Library import verified. Backup pending.\n'+row['reason'])
            return
        self.desk.job({'op':'view','row':row},lambda model:self.show_model(model,track,notice,advance=advance),
                      lambda error:self.view_error(error, notice))

    def view_error(self,error,notice=None):
        self.model = {}
        self.show_empty(True)
        self.empty.setText(f"Could not open {self.row['name']}. {error}")
        self.status.setText(notice or '')
        if self.row['ready']:
            self.ready.setText('Remove from queue')
            self.ready.setAccessibleName('Remove from queue')
            self.ready.setEnabled(True)
            self.ready.show()

    def retry_selected_backup(self):
        row = self.row
        self.progress.show()
        self.meter.show()
        step = 'source cleanup' if row.get('cleanup') else 'album backup'
        self.status.setText(f"Retrying {step} for {row['name']}")
        self.desk.job(dict(op='retry_backup', row=row),
                      lambda result:self.completed(row, result),
                      lambda error:self.load(row['id'], notice=error))

    def select_album(self,index):
        if index<0:
            return
        target = next(r for r in self.rows if r['id'] == self.picker.itemData(index))
        self.disarm()
        if self.edits:
            with QSignalBlocker(self.picker):
                self.picker.setCurrentIndex(self.picker.findData(self.row['id']))
            self.save_then(lambda:self.load(target['id']))
        else:
            self.open_row(target)

    def show_model(self,model,path=None,notice=None, *, advance=False):
        self.model = model
        self.row['revision'] = model['revision']
        self.show_empty(False)
        self.name.setText(model['album']['album'] or self.row['name'])
        self.artist.setText(f"{model['album']['album_artist']}   /   {len(model['tracks'])} tracks")
        self.cover.set_art(base64.b64decode(model['image']) if model.get('image') else None)
        self.cover_name.setText(model['cover_name'])
        self.cover_name.setToolTip('Click the cover to enlarge')
        with QSignalBlocker(self.track):
            self.track.clear()
            for p,info in model['tracks'].items():
                flag = ' ◆' if info['reason'] and not info['resolved'] else ''
                self.track.addItem(f"{info['values']['track_number']}   {info['values']['title']}{flag}",p)
            if advance and path in model['tracks']:
                if path in self.flags():
                    notice = 'This track still needs a recording choice.'
                else:
                    target = self.next_flagged_path(path)
                    if target is None:
                        notice = 'Choice saved. No flagged tracks left on this album.'
                    else:
                        path = target
            if path not in model['tracks']:
                path = next(iter(self.flags()),None)
            self.track.setCurrentIndex(max(0,self.track.findData(path)))
        self.select_track(self.track.currentIndex())
        self.status.setText(notice or self.row['blocked'])
        self.disarm()

    def value(self,path,key):
        source = self.model['tracks'][path]['values'] if path else self.model['album']
        return self.edits.get((path,key),source.get(key)) or ''

    def flags(self):
        return [p for p,t in self.model['tracks'].items() if t['reason'] and not t['resolved']
                and (self.model.get('chosen') or (p,'title') not in self.edits)]

    def collisions(self):
        slots = {}
        for path in self.model['tracks']:
            d = self.value(path,'disc_number') or '1'
            n = self.value(path,'track_number')
            if n.isdecimal() and int(n)>0:
                slots.setdefault((int(d) if d.isdecimal() else d,int(n)),[]).append(path)
        return [paths for paths in slots.values() if len(paths)>1]

    def select_track(self,index):
        path = self.track.itemData(index)
        if not path or path not in self.model.get('tracks',{}):
            return
        if path != self.current:
            self.choices.setCurrentIndex(-1)
        self.current = path
        self.disarm()
        self.fill()
        self.decisions()

    def fill(self):
        path = self.current
        for items,scope in ((ALBUM,None),(TRACK,path)):
            for key,_ in items:
                field = self.fields[key]
                value = self.value(scope,key)
                source = self.model['originals'][key] if scope is None else self.model['source'][path][key]
                single = self.value(None,'disc_total')=='1' and key=='disc_number'
                locked = key in ('track_total','disc_total') and bool(self.model['chosen'])
                field.setEnabled(not locked and not single)
                field.setText('' if single else value)
                field.setPlaceholderText('Omitted · single disc' if single else '')
                field.setToolTip(('Single-disc releases omit both disc tags. ' if key in ('disc_number','disc_total') else '')+
                                 f'On file · {source or "Missing"}')
                self.tint(field, bool(not single and value != (source or '') and (value or (scope,key) in self.edits)))

    def tint(self,field,changed):
        if field.property('changed') != changed:
            field.setProperty('changed',changed)
            field.style().unpolish(field)
            field.style().polish(field)

    def edited(self,path,key,value):
        if not self.model:
            return
        self.edits[path,key] = value
        self.disarm()
        self.tint(self.fields[key],True)
        if key=='disc_total':
            self.fill()
        self.decisions()

    def decisions(self):
        path = self.current
        flags = self.flags()
        duplicates = self.collisions()
        bad = set(flags) | {p for group in duplicates for p in group}
        info = self.model['tracks'][path]
        reason = info['reason'] if path in flags else ''
        collision = next((group for group in duplicates if path in group),None)
        if collision:
            reason = 'Shared track number · ' + ' / '.join(Path(p).name for p in collision)
        special = self.model.get('question')
        self.special.setText('Resolve issue' if special else 'Recheck library file' if self.row['file_check']
                             else 'Recheck && import album')
        self.special.setVisible(bool(special or self.row['file_check'] or (not self.edits and not self.row['ready'])))
        self.group.setVisible(bool(duplicates))
        self.compare.setVisible(self.row["id"] in self.conflicts)
        self.reason.setText(reason or (self.row['reason'] if not bad and not self.row['ready']
                            and not any(t['reason'] for t in self.model['tracks'].values()) else ''))
        self.reason.setVisible(bool(self.reason.text()))
        self.options.setVisible(path in flags and not self.model['chosen'])
        selected = self.choices.currentData() if self.choices.currentIndex() > 0 else None
        self.choices.clear()
        current_title, current_artist = self.value(path,'title'),self.value(path,'artist')
        self.choices.addItem('Keep '+current_title, (current_title,current_artist))
        for title,artist in info['choices']:
            self.choices.addItem(f'{title}   /   {artist}',(title,artist))
            if selected == (title,artist):
                self.choices.setCurrentIndex(self.choices.count()-1)
        count = len(self.model['tracks'])
        self.progress.setText(f'{len(flags)} recording choices   ·   {count-len(bad)}/{count} tracks ready')
        self.meter.setRange(0,count)
        self.meter.setValue(count-len(bad))
        self.next.setEnabled(bool(bad))
        self.save.setVisible(bool(self.edits))
        queued = self.row['ready'] and not self.edits
        caption = 'Remove from queue' if queued else 'Mark reviewed && next'
        self.ready.setText(caption)
        self.ready.setAccessibleName(caption.replace('&&','and'))
        self.ready.setVisible(True)
        self.ready.setEnabled(queued or not (bad or special))
        self.ready.setToolTip('Keep the edits and return this album to Needs review.' if queued else
                              'Resolve the flagged choices first.' if bad or special else
                              'Save these choices for Apply All and open the next album.')
        self.apply.setEnabled(not bad and not special)

    def next_flagged_path(self, after):
        paths = list(self.model['tracks'])
        flags = set(self.flags()) | {p for group in self.collisions() for p in group}
        start = paths.index(after) + 1
        return next((p for p in paths[start:] + paths[:start] if p in flags), None)

    def next_flagged(self):
        target = self.next_flagged_path(self.current)
        if target:
            self.track.setCurrentIndex(self.track.findData(target))
            self.select_track(self.track.currentIndex())

    def use_choice(self):
        choice = self.choices.currentData()
        if not choice:
            return
        path = self.current
        title, artist = choice
        edits = {**self.edits, (path,'title'):title, (path,'artist'):artist}

        def saved():
            self.populate(self.rows, self.row['id'], path, 'Choice saved.', advance=True)

        self.save_then(saved, edits=edits)

    def save_then(self,after, *, edits=None):
        if edits is None:
            edits = self.edits
        if not edits:
            after()
            return
        changes = []
        single = self.value(None,'disc_total')=='1'
        for (p,k),v in edits.items():
            if k=='disc_number' and single:
                continue
            if k=='disc_total':
                changes.append([None,'disc_layout','single' if single else 'multiple'])
            field = 'per_disc_totals' if k=='track_total' and not single else k
            value = None if k=='genre' and (not v or v.casefold()=='unknown') else v
            changes.append([p,field,value])
        def saved(_):
            self.edits.clear()
            self.desk.job({'op':'queue'},rebound)
        def rebound(rows):
            fresh = next((r for r in rows if r['id']==self.row['id']),None)
            if not fresh:
                self.populate(rows)
                return
            self.rows, self.row = rows, fresh
            after()
        self.desk.job({'op':'save','row':self.row,'value':changes,
                       'source_fingerprint':self.model['source_fingerprint']},saved)

    def save_edits(self):
        self.save_then(lambda:self.populate(self.rows,self.row['id'],self.current,'Edits saved.'))

    def action(self,op,**extra):
        self.disarm()
        def submit():
            row, path = self.row, self.current
            def done(result):
                if op=='native':
                    dialog_text(self,'Native file tags',result['message'])
                elif op=='play':
                    self.status.setText(result['message'])
                else:
                    self.load(row['folder'],path,result['message'])
            self.desk.job(dict(op=op,row=row,**extra),done)
        self.save_then(submit)

    def toggle_reviewed(self):
        self.disarm()
        if self.row['ready'] and not self.edits:
            row = self.row
            self.desk.job(dict(op='unready',row=row),
                          lambda result:self.load(row['id'], self.current, result['message']))
            return
        def mark():
            row = self.row
            start = self.rows.index(row) + 1
            order = self.rows[start:] + self.rows[:start-1]
            next_id = next((r['id'] for r in order if self.scope_for(r) == 0 and not r['backup']), None)
            def added(_):
                self.scope.setCurrentIndex(0)
                self.load(next_id, notice=f"✓ {row['name']} added to Apply All.")
            self.desk.job(dict(op='ready',row=row,value=self.model['source_fingerprint']),added)
        self.save_then(mark)

    def group_copies(self):
        if self.model.get('reset_draft'):
            if QMessageBox.question(self,'Regroup duplicate files','Regroup this album and recheck its release mapping?') != QMessageBox.StandardButton.Yes:
                return
        self.action('group')

    def completed(self, row, result):
        self.desk.ingest.reviewed(row)
        self.load(notice=f"✓ {row['name']} · {result['message']}")

    def verify(self):
        if self.token:
            token,self.token = self.token,None
            row = self.row
            self.desk.job(dict(op='confirm',row=row,token=token),
                lambda result:self.completed(row,result),self.verify_error)
            return
        def preview():
            self.desk.job(dict(op='preview',row=self.row),self.arm,self.verify_error)
        self.save_then(preview)

    def arm(self,result):
        self.token = result['token']
        self.apply.setText('Confirm?')
        retained = json.loads(result['message']).get('retained_library_tags') or []
        note = (' Existing library tags will be kept on ' + ', '.join(retained[:3]) +
                (f' and {len(retained)-3} more.' if len(retained)>3 else '.')) if retained else ''
        self.status.setText(f"Ready to apply and verify {self.row['name']}." + note)

    def verify_error(self,error):
        self.backup.finish()
        self.load(self.row['id'],self.current,error)

    def verify_all(self):
        rows = [r for r in self.rows if r['ready']]
        signature = [(r['id'], r['revision']) for r in rows]
        if not signature:
            return
        if self.edits:
            self.save_then(lambda:self.load(self.row['id'],self.current,
                           'Edits saved. Mark this album reviewed to include these changes.'))
            return
        total = len(rows)
        if self.batch_signature != signature:
            self.disarm()
            self.batch_signature = signature
            self.batch.setText(f'Confirm Apply All ({total})?')
            self.status.setText(f'Click again to apply and verify {total} reviewed album' + ('.' if total==1 else 's.'))
            return
        self.disarm()
        self.batch_busy = True
        self.show_empty(True)
        self.meter.show()
        self.progress.show()
        self.status.clear()
        errors = []
        self.results.hide()
        def process(index):
            if index == total:
                self.batch_busy = False
                if errors:
                    self.scope.setCurrentIndex(0)
                needs = 'needs' if len(errors)==1 else 'need'
                notice = f'{total-len(errors)} verified · {len(errors)} {needs} attention.'
                self.last_problems = errors
                self.results.setVisible(bool(errors))
                if errors:
                    notice += ' Open Batch details for the album names and reasons.'
                self.load(notice=notice)
                return
            row = rows[index]
            self.empty.setText(f"Applying album {index+1} of {total}  ·  {row['name']}")
            def failed(error):
                errors.append(row['name'] + '\n' + error)
                process(index+1)
            def verified(_):
                self.desk.ingest.reviewed(row)
                process(index+1)
            self.desk.job(dict(op='batch_apply',row=row),verified,failed)
        process(0)

    def show_batch_problems(self):
        dialog_text(self, 'Albums that need attention', '\n\n'.join(self.last_problems))

    def verify_event(self,event):
        if event['type'] == 'backup_start' and event.get('review'):
            count = event['tracks']
            self.meter.setRange(0,count)
            self.meter.setValue(count)
            tint(self.progress,'success')
            tint(self.meter,'success')
            self.progress.setText(f'✓ {count}/{count} tracks verified')
            self.backup.update_event(event)
            return
        if event['type'] in ('backup_album','backup_progress'):
            self.backup.update_event(event)
            return
        if self.backup.start is not None:
            return
        if event['type'] in ('verify_progress','file_progress') and event.get('total'):
            n,total = event['index'],event['total']
            phase = event.get('phase') or 'Verifying'
            self.meter.setRange(0,total)
            self.meter.setValue(n)
            self.progress.setText(f"{phase} {n}/{total} · {n*100//total}%")
        elif event['type'] in ('stage','pass'):
            self.meter.setRange(0,0)
            self.progress.setText(event.get('label') or 'Verifying')

    def remember_conflict(self,row,paths):
        self.conflicts[row['id']] = paths

    def compare_files(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QInputDialog
        paths = self.conflicts.get(self.row['id'])
        if not paths:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle('Compare library copy')
        layout = QVBoxLayout(dlg)
        for key,title in (('staged','Staged track'),('library','Library track')):
            path = paths[key]
            layout.addWidget(label(path,'muted',True))
            layout.addWidget(button('Play '+title.lower(),lambda p=path:QDesktopServices.openUrl(QUrl.fromLocalFile(p))))
        def distinct():
            value,ok = QInputDialog.getText(dlg,'Separate edition','Album name including edition',text=self.value(None,'album'))
            if ok and value.strip() and value.strip()!=self.value(None,'album'):
                dlg.accept()
                self.edits[None,'album'] = value.strip()
                self.conflicts.pop(self.row['id'],None)
                self.save_edits()
        layout.addWidget(button('File as a separate edition…',distinct))
        def keep():
            dlg.accept()
            index = self.picker.currentIndex()
            if self.picker.count()>1:
                index = (index+1)%self.picker.count()
                self.picker.setCurrentIndex(index)
                self.select_album(index)
            self.status.setText('Library copy kept. The staged delivery remains in Review.')
        layout.addWidget(button('Keep library copy and defer this delivery',keep))
        layout.addWidget(button('Close',dlg.reject))
        dlg.exec()

    def release_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle('Release & artwork')
        layout = QVBoxLayout(dlg)
        layout.addWidget(label('Release matches','section'))
        release = QComboBox()
        full = self.model.get('all_editions')
        def populate(show_all=False):
            selected = release.currentData() if release.count() else self.model['chosen']
            release.clear()
            release.addItem('Select a release','')
            for name, identifier in (full if show_all else self.model['editions']):
                release.addItem(name, identifier)
            release.setCurrentIndex(max(0, release.findData(selected)))
        populate()
        layout.addWidget(release)
        if full:
            expand = QCheckBox(f'Show all {len(full)} editions')
            expand.toggled.connect(populate)
            layout.addWidget(expand)
        typed = QLineEdit()
        typed.setPlaceholderText('MusicBrainz release ID or URL')
        layout.addWidget(typed)
        def use():
            value = typed.text().strip() or release.currentData()
            if value:
                dlg.accept()
                self.action('release',value=value)
        layout.addWidget(button('Use release tags',use,'primary'))
        if self.model['chosen']:
            slots = QComboBox()
            for name,pos in self.model['slots']:
                slots.addItem(name,pos)
            layout.addWidget(label('Release slot for '+Path(self.current).name))
            layout.addWidget(slots)
            def map_slot():
                if slots.currentData():
                    dlg.accept()
                    self.action('map',track=self.current,value=[self.model['chosen'],slots.currentData()])
            layout.addWidget(button('Map selected track',map_slot))
        def artwork():
            path,_ = QFileDialog.getOpenFileName(dlg,'Select front cover','','Images (*.png *.jpg *.jpeg *.webp)')
            if path:
                dlg.accept()
                self.action('cover',value=path)
        layout.addWidget(button('Choose front cover…',artwork))
        layout.addWidget(button('Close',dlg.reject))
        dlg.resize(680,255)
        dlg.exec()

    def resolve_special(self):
        question = self.model.get('question')
        if not question:
            self.action('check' if self.row['file_check'] else 'recheck')
            return
        dlg = QDialog(self)
        dlg.setWindowTitle('Review decision')
        layout = QVBoxLayout(dlg)
        layout.addWidget(label(question['prompt'],'section',True))
        for i, option in enumerate(question['options']):
            def choose(index=i):
                dlg.accept()
                self.action('answer',value=index,token=question['token'])
            layout.addWidget(button(option['label'],choose))
        layout.addWidget(button('Decide later',dlg.reject))
        dlg.exec()

    def show_tags(self):
        from PySide6.QtWidgets import QTableWidget,QTableWidgetItem,QHeaderView
        dlg = QDialog(self)
        dlg.setWindowTitle('All file tags')
        layout = QVBoxLayout(dlg)
        table = QTableWidget(len(ALBUM)+len(TRACK),3)
        table.setHorizontalHeaderLabels(['Tag','On file','Will save'])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for index,(key,name) in enumerate((*ALBUM,*TRACK)):
            after = self.value(None if (key,name) in ALBUM else self.current,key)
            if key in ('disc_total','disc_number') and self.value(None,'disc_total')=='1':
                after='Omitted'
            for col,value in enumerate((name,self.model['source'][self.current].get(key) or 'Missing',after or 'Missing')):
                table.setItem(index,col,QTableWidgetItem(value))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table)
        def native():
            dlg.accept()
            self.action('native',track=self.current)
        layout.addWidget(button('Show native tags',native))
        layout.addWidget(button('Play track',lambda:(dlg.accept(),self.action('play',track=self.current))))
        layout.addWidget(button('Close',dlg.accept))
        dlg.resize(770,470)
        dlg.exec()

