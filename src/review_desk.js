'use strict';
const el = id => document.getElementById('mx-' + id);
const all = query => [...document.querySelectorAll(query)];
const leaf = path => path.split('/').pop();
const labels = {album:'Album name', album_artist:'Album artist', track_total:'Track total', date:'Release date',
  genre:'Genre', disc_total:'Disc total', title:'Title', artist:'Track artist', track_number:'Track number', disc_number:'Disc number'};
const key = location.hash.slice(1) || sessionStorage.getItem('mixie-review');
if (location.hash) { sessionStorage.setItem('mixie-review', key); history.replaceState(null, '', '/'); }
let queue = [], id = '', model = null, track = '', approval = '', busy = false, picture = '', pictureKey = '';
let resetRelease = false, discard = false, question = null;
const edits = new Map();
const keyOf = (path, field) => JSON.stringify([path,field]);
const paths = () => Object.keys(model.tracks);
const value = (path, field) => edits.get(keyOf(path,field)) ?? (path ? model.tracks[path].values[field] : model.album[field]) ?? '';
const single = () => String(value(null,'disc_total')) === '1';
const notes = s => { el('message').textContent = s || ''; };
function disarm() {
  approval = ''; resetRelease = false; discard = false;
  el('apply').textContent = 'Apply & verify album';
  el('reload').textContent = 'Reload'; el('group').textContent = 'Check duplicate files';
}
function option(text, value) { return new Option(text,String(value)); }
function button(text, fn) {
  const node = document.createElement('button'); node.type = 'button'; node.textContent = text;
  node.addEventListener('click', () => run(fn)); return node;
}
async function api(op, extra={}) {
  const response = await fetch('/api', {method:'POST', cache:'no-store',
    headers:{'Content-Type':'application/json', 'X-Mixie-Key':key || ''},
    body:JSON.stringify({op,id,revision:model?.revision,...extra})});
  if (response.status===403) throw Error('Open Manual Review in the running MIXIE workstation to reconnect.');
  if (response.ok && op==='art') return response.blob();
  const data = await response.json(); if (!response.ok) throw Error(data.error); return data;
}
async function run(fn) {
  if (busy) return;
  busy = true;
  const region = document.querySelector('.mx-window');
  region.setAttribute('aria-busy','true');
  const active = document.activeElement;
  const inputs = all('button,input,select,summary');
  // Native keyboard edits during an outstanding write must not race the preview.
  for (const input of inputs) input.inert = true;
  try { await fn(); }
  catch(error) { disarm(); notes(error.message); }
  finally {
    busy = false; region.removeAttribute('aria-busy');
    for (const input of inputs) input.inert = false;
    if (active?.isConnected && document.activeElement===document.body && !active.disabled) active.focus({preventScroll:true});
  }
}
function flags() {
  return paths().filter(p => model.tracks[p].reason && !model.tracks[p].resolved &&
    (model.chosen ? !Object.hasOwn(model.mapped,p) : !edits.has(keyOf(p,'title'))));
}
function overlaps() {
  const bySlot = new Map();
  for (const p of paths()) {
    const n = Number(value(p,'track_number')); if (!Number.isInteger(n) || n<1) continue;
    const disc = single() ? 1 : Number(value(p,'disc_number')) || 1;
    const k = disc + '.' + n;
    if (!bySlot.has(k)) bySlot.set(k,{disc,n,paths:[]});
    bySlot.get(k).paths.push(p);
  }
  return [...bySlot.values()].filter(group => group.paths.length > 1);
}
function fillQueue() {
  const picker = el('queue'); picker.replaceChildren(...queue.map((q,i) => option((i+1)+' / '+queue.length+' · '+q.name,q.id)));
  picker.value = id; picker.hidden = !queue.length;
}
async function reload(preferred=id, folder='', preferredTrack=track) {
  const updated = await api('queue');
  const selected = updated.find(row=>row.id===preferred) || updated.find(row=>row.folder===folder) || updated[0];
  if (!selected) {
    queue = updated; id=''; model=null; edits.clear(); fillQueue(); disarm();
    el('album-panel').hidden = el('track-panel').hidden = true;
    el('apply').disabled = true; el('meter').max=1; el('meter').value=1; el('status').textContent='Review queue empty';
    await drawCover(null); notes(''); return;
  }
  const previousId = id;
  const fresh = await api('view',{id:selected.id});
  queue = updated; id = selected.id; model = fresh; edits.clear(); disarm(); fillQueue();
  const list = paths();
  track = list.includes(preferredTrack) ? preferredTrack : flags()[0] || overlaps()[0]?.paths[0] || list[0];
  el('album-panel').hidden = el('track-panel').hidden = false; el('apply').disabled = !list.length;
  if (previousId!==id) { el('release-panel').hidden=true; el('release').setAttribute('aria-expanded','false'); }
  el('sources').hidden=true; el('release-id').value='';
  el('candidate').replaceChildren(option('Select a catalog release',''),...model.editions.map(([label,id])=>option(label,id)));
  el('candidate').value = model.chosen || ''; el('slot').replaceChildren(...model.slots.map(([label,pos])=>option(label,JSON.stringify(pos))));
  el('remap').hidden = !model.chosen;
  question = null;
  if (model.has_question) question = (await api('question')).message;
  render(); await drawCover(model.cover); notes('');
}
async function drawCover(hash) {
  if (!hash || hash!==pictureKey) {
    if (picture) URL.revokeObjectURL(picture);
    picture=''; pictureKey='';
    if (hash) { picture=URL.createObjectURL(await api('art',{id:hash})); pictureKey=hash; }
  }
  for (const id of ['cover','full-art']) {
    if (picture) el(id).src=picture; else el(id).removeAttribute('src');
  }
  el('cover').hidden=!picture; el('no-cover').hidden=!!picture; el('open-art').disabled=!picture;
  el('cover-name').textContent=model?.cover_name || '';
}
function displaySource(field) {
  const grouped=new Map();
  for(const path of paths()) {
    const val=model.source[path][field] || 'Missing';
    if (!grouped.has(val)) grouped.set(val,[]);
    grouped.get(val).push(leaf(path));
  }
  el('source-heading').textContent=labels[field]+' on file';
  el('source-list').replaceChildren(...[...grouped].map(([value,files])=>{
    const line=document.createElement('p');line.textContent=value+' ('+files.length+') · '+files.join(' / ');return line;
  })); el('sources').hidden=false;
}
function renderTable() {
  if (!model) return;
  el('rows').replaceChildren(...Object.entries(labels).map(([k,label])=>{
    const row=document.createElement('tr');
    const p=Object.hasOwn(model.album,k) ? null : track;
    const after=single() && ['disc_number','disc_total'].includes(k) ? 'Omitted' : value(p,k) || (k==='genre'?'Unknown':'Missing');
    for(const v of [label,model.source[track][k] || 'Missing',after]) { const cell=row.insertCell();cell.textContent=v; }
    return row;
  }));
}
function progress() {
  const unresolved=flags(), collisions=overlaps();
  const blocked=new Set([...unresolved,...collisions.flatMap(c=>c.paths)]);
  const n=paths().length;
  el('status').textContent=(n-blocked.size)+' / '+n+' tracks ready'; el('meter').max=Math.max(1,n); el('meter').value=n-blocked.size;
  el('remain').textContent=unresolved.length+' recording '+(unresolved.length===1?'choice':'choices')+' left'+
    (collisions.length?' · '+collisions.length+' shared '+(collisions.length===1?'slot':'slots'):'');
  el('next').disabled=!blocked.size;
  el('conflict').hidden=!collisions.length;
  if (collisions.length) {
    const c=collisions.find(c=>c.paths.includes(track)) || collisions[0];
    el('conflict-text').textContent='Disc '+c.disc+', track '+c.n+' is shared by '+c.paths.map(leaf).join(' and ')+'.';
  }
  el('save').hidden=!edits.size;
  el('album-heading').textContent=value(null,'album'); el('artist-heading').textContent=value(null,'album_artist');
}
function render() {
  const info=model.tracks[track], unresolved=flags();
  el('count').textContent='/ '+paths().length+' tracks';
  el('track').replaceChildren(...paths().map(p=>option((value(p,'track_number')||'?').toString().padStart(2,'0')+'  '+(value(p,'title')||leaf(p))+(unresolved.includes(p)?'  ◆':''),p)));
  el('track').value=track;
  for(const field of all('[data-album],[data-track]')) {
    const k=field.dataset.album || field.dataset.track, p=field.dataset.album ? null : track;
    field.value=value(p,k);
    field.disabled=k==='disc_number' && single() || !!model.chosen && ['track_total','disc_total'].includes(k);
    if(k==='disc_number') {field.placeholder=single()?'Omitted':''; if(single()) field.value='';}
    if(k==='track_total') field.placeholder=single()?'Track total':'Disc 1: 12; Disc 2: 8';
    if(p) el('file-'+k).textContent=field.value===(model.source[p][k]||'')?'':'On file · '+(model.source[p][k]||'Missing');
  }
  for(const slot of all('[data-source]')) {
    const field=slot.dataset.source, source=model.originals[field] || 'Missing';
    const different=source!==String(value(null,field));
    if (source.startsWith('Mixed')) {
      const b=button('On file · Mixed values',()=>displaySource(field)); b.className='source';slot.replaceChildren(b);
    } else {
      const note=document.createElement('small');note.className='source';
      note.textContent=field==='disc_total' && single()?'1 disc · disc tags omitted':different?'On file · '+source:'';
      slot.replaceChildren(note);
    }
  }
  el('decision').hidden=!info.reason;
  el('reason').textContent=info.reason && !unresolved.includes(track)?'Decision saved · '+info.reason:info.reason;
  const choices=el('choices');choices.replaceChildren();
  if (info.reason && model.chosen) {
    choices.append(button('Choose release slot',()=>{releasePanel(true);el('slot').focus();}));
  } else if (info.reason) {
    const options=[[value(track,'title'),value(track,'artist')],...info.choices];
    options.forEach(([title,artist],i)=>{
      const caption=i===0?'Keep '+(title || 'displayed tags'):title+(artist!==value(track,'artist')?' / '+artist:'');
      choices.append(button(caption,async()=>{
        disarm(); edits.set(keyOf(track,'title'),title); edits.set(keyOf(track,'artist'),artist);
        notes('Saving recording choice…'); await save(); notes('Saved the recording choice for '+title+'.');
      }));
    });
    choices.append(button('Play track',async()=>notes((await api('play',{track})).message)));
  }
  const showReason = !info.reason && !paths().some(p=>model.tracks[p].reason) && !overlaps().length &&
    !question && !model.file_check && model.reason;
  el('album-reason').hidden=!showReason; el('album-reason-text').textContent=showReason || '';
  el('special').hidden=!question && !model.file_check;
  el('special-reason').textContent=question?.prompt || (model.file_check?model.reason:'');
  el('special-choices').replaceChildren();
  if(question) question.options.forEach((name,i)=>el('special-choices').append(button(name,()=>mutate('answer',{value:i,token:question.token}))));
  if(model.file_check) el('special-choices').append(button('Recheck library file',()=>mutate('check')));
  el('native-text').textContent=''; progress(); renderTable();
}
async function save() {
  if (!edits.size) return;
  const changes=[];
  for(const [key,v] of edits) {
    const [path,k]=JSON.parse(key);
    if(k==='disc_number' && single()) continue;
    if(k==='disc_total') changes.push([null,'disc_layout',v==='1'?'single':'multiple']);
    changes.push([path,k==='track_total'&&!single()?'per_disc_totals':k,k==='genre'&&(!v || v.toLowerCase()==='unknown')?null:v]);
  }
  if(changes.length) await api('save',{value:changes});
  await reload(id,'',track);
}
async function mutate(op,extra={}) {
  disarm(); const folder=queue.find(q=>q.id===id)?.folder;
  const p=track;await save();
  notes(op==='group'?'Fingerprinting the selected album and checking source copies…':'Checking the selected album…');
  const reply=await api(op,extra);
  await reload(id,folder,p); notes(reply.message);
}
function releasePanel(open) { el('release-panel').hidden=!open; el('release').setAttribute('aria-expanded',String(open)); }
all('[data-album],[data-track]').forEach(input=>input.addEventListener('input',()=>{
  disarm(); notes(''); const k=input.dataset.album || input.dataset.track,p=input.dataset.album?null:track;
  edits.set(keyOf(p,k),input.value);
  if(k==='disc_total') { el('disc_number').disabled=single();el('disc_number').value=single()?'':value(track,'disc_number'); }
  progress();renderTable();
}));
function on(id,fn) {el(id).addEventListener('click',()=>run(fn));}
el('queue').addEventListener('change',()=>run(async()=>{
  const selected=el('queue').value;el('queue').value=id;await save();await reload(selected,'','');
}));
el('track').addEventListener('change',()=>{ if(busy) return;disarm();notes('');track=el('track').value;render(); });
on('next',()=>{ disarm();const ordered=paths(),index=ordered.indexOf(track);
  const candidates=new Set([...flags(),...overlaps().flatMap(o=>o.paths)]);
  track=[...ordered.slice(index+1),...ordered.slice(0,index+1)].find(p=>candidates.has(p))||track;render(); });
on('release',()=>{disarm();releasePanel(el('release-panel').hidden);});
on('close-release',()=>releasePanel(false));on('close-sources',()=>{el('sources').hidden=true;});
on('use',()=>{const v=el('release-id').value.trim() || el('candidate').value;if(!v)throw Error('Choose a release or enter its ID.');return mutate('release',{value:v});});
on('map',()=>{if(!el('slot').value)throw Error('Choose a release slot.');return mutate('map',{track,value:[model.chosen,JSON.parse(el('slot').value)]});});
el('art-file').addEventListener('change',()=>run(async()=>{
  const file=el('art-file').files[0]; if(!file) return;
  try {
    if(file.size>20000000) throw Error('Choose an album image under 20 MB.');
    disarm(); await save();
    const result=await fetch('/artwork',{method:'POST',headers:{'Content-Type':'application/octet-stream',
      'X-Mixie-Key':key, 'X-Mixie-Album':id,'X-Mixie-Revision':model.revision},body:file});
    if(result.status===403)throw Error('Reopen Review in MIXIE.');
    const data=await result.json();if(!result.ok)throw Error(data.error);
    await reload();notes(data.message);
  } finally {el('art-file').value='';}
}));
on('save',async()=>{await save();notes('Album edits saved.');});
on('group',async()=>{
  if(model.reset_draft && !resetRelease) {disarm();resetRelease=true;el('group').textContent='Confirm regroup?';
    notes('Grouping verified copies will reopen the release mapping. Your individual tag edits will carry over.');return;}
  return mutate('group');
});
on('play',async()=>notes((await api('play',{track})).message));
on('native',async()=>{el('native-text').textContent=(await api('tags',{track})).message;});
on('reload',async()=>{if(edits.size && !discard){disarm();discard=true;el('reload').textContent='Discard & reload?';notes('Save edits to keep them, or press again to reload the on-file values.');return;}await reload();});
on('open-art',()=>el('lightbox').showModal());on('close-art',()=>el('lightbox').close());
on('apply',async()=>{
  if(approval) { const token=approval;disarm();notes('Verifying tracks, library import and backups…');
    const done=await api('confirm',{token}); await reload(id,'',''); notes(done.message);return; }
  await save();notes('Checking the album before confirmation…');
  const p=flags()[0] || overlaps()[0]?.paths[0]; if(p){track=p;render();}
  const preview=await api('preview');
  if(!preview.token)throw Error('This album has no current verification preview.');
  approval=preview.token;el('apply').textContent='Confirm?';notes('Press Confirm? to apply these tags and verify the album.');
});
window.addEventListener('beforeunload',event=>{if(edits.size){event.preventDefault();event.returnValue='';}});
run(()=>reload());
