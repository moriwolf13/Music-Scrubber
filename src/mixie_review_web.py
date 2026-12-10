"""Local graphical Review for the running MIXIE workstation."""
from collections import OrderedDict
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import tempfile
from threading import Lock, Thread
from urllib.parse import urlsplit

ASSETS = {'/': ('review_desk.html', 'text/html; charset=utf-8'),
          '/desk.css': ('review_desk.css', 'text/css; charset=utf-8'),
          '/desk.js': ('review_desk.js', 'text/javascript; charset=utf-8')}
ACTIONS = {'save': 'form-edit', 'release': 'edition-choose', 'map': 'edition-map',
           'group': 'group-copies', 'check': 'recheck-file', 'preview': 'preview-choice',
           'confirm': 'confirm-apply', 'tags': 'native-tags', 'play': 'play-selected',
           'question': 'get-question', 'answer': 'answer-question'}
PUBLIC_LABEL = {'form-edit':'Saved edits', 'edition-choose':'Selected release', 'edition-map':'Mapped track',
                'group-copies':'Checked duplicate files', 'recheck-file':'Rechecked library file',
                'preview-choice':'Apply preview', 'confirm-apply':'Apply & verify', 'answer-question':'Review decision'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


from mixie_workstation import review_revision


def album_id(row):
    return digest([row['import_name'], sorted(row['tracks'])])


class Desk:
    def __init__(self, *, notify, available, queue=None, action=None):
        from mixie_gui import pending_reviews, review_action
        self.queue = queue or pending_reviews
        self.action = action or review_action
        self.notify, self.available = notify, available
        self.secret = secrets.token_urlsafe(32)
        self.covers = OrderedDict()
        self.lock = Lock()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.desk = self
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)
        self.url = self.origin + '/#' + self.secret
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval':0.1}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def set_cover(self, album, revision, raw):
        from mixie_artwork import normalized_image
        if not self.available():
            raise ValueError('MIXIE is busy. Reopen Review after the current operation.')
        row = next((r for r in self.queue(include_reviewed=True) if album_id(r) == album), None)
        if row is None or not isinstance(revision,str) or len(revision) != 64:
            raise ValueError('Reopen this album before choosing artwork.')
        data, mime = normalized_image(raw)
        with tempfile.NamedTemporaryFile(suffix='.png' if mime == 'image/png' else '.jpg') as f:
            f.write(data)
            f.flush()
            self.action(row,'edit-choice','cover',None,f.name,None,None,revision=revision)
        self.notify(row['album'], 'Artwork', 'Saved the chosen front cover.', None)
        return {'message':'Front cover saved.'}

    def handle(self, data):
        from mixie_review_display import ALBUM, TRACK
        if not self.available():
            raise ValueError('MIXIE is busy. Finish the current operation and reopen Review.')
        op = data.get('op')
        if op == 'art':
            picture = self.covers.get(data.get('id'))
            if picture is None:
                raise ValueError('Reload the album to display its cover.')
            return picture
        rows = self.queue(include_reviewed=True)
        if op == 'queue':
            return [{'id':album_id(row), 'name':row['album'], 'folder':row['import_name'],
                     'count':len(row['tracks'])} for row in rows if row.get('album') and row.get('tracks')]
        row = next((item for item in rows if album_id(item) == data.get('id')), None)
        if not row:
            raise ValueError('This album has left the queue or its track list changed. Reload Review.')
        path = data.get('track')
        if path is not None and path not in row['tracks']:
            raise ValueError('Choose a track from this album.')
        if op == 'view':
            model, _ = self.action(row,'desk-view',None,None,None,None,None)
            art = model.pop('cover_data', None)
            if art:
                key = hashlib.sha256(art).hexdigest()
                self.covers[key] = art
                self.covers.move_to_end(key)
                while len(self.covers) > 3:
                    self.covers.popitem(last=False)
                model['cover'] = key
            model.update(reason=row.get('reason',''), file_check=row.get('has_file_check',False),
                         has_question=row.get('has_question',False))
            return model
        if op not in ACTIONS:
            raise ValueError('Unknown Review action.')
        action = ACTIONS[op]
        label = PUBLIC_LABEL.get(action, action)
        revision = data.get('revision')
        if not isinstance(revision,str) or len(revision) != 64:
            raise ValueError('Reload this album before continuing.')
        value, token = data.get('value'), data.get('token')
        try:
            if op == 'save':
                if not isinstance(value,list) or len(value)>16+len(row['tracks'])*4:
                    raise ValueError('Invalid tag edits.')
                for relative, key, item in value:
                    keys = set(dict(TRACK)) if relative in row['tracks'] else (
                        set(dict(ALBUM)) | {'disc_layout','per_disc_totals'} if relative is None else set())
                    if key not in keys or (not isinstance(item,str) and item is not None):
                        raise ValueError('Choose an editable tag on this album.')
            if op == 'map':
                if not isinstance(value,list) or len(value)!=2 or path is None:
                    raise ValueError('Select a release track.')
                release, position = value
                if (not isinstance(position,list) or len(position)!=2
                        or any(type(part) is not int or part <= 0 for part in position)):
                    raise ValueError('Choose a valid disc and track from the release.')
                value = (release,tuple(position))
            result, next_token = self.action(row,action,None,path,value,None,token,revision=revision)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
            self.notify(row['album'], label, str(error), path)
            raise
        if action in PUBLIC_LABEL:
            self.notify(row['album'], label, 'Ready for confirmation' if op=='preview' else str(result).splitlines()[0], path)
        if op == 'question' and result:
            # Only the visible text, choices and source-bound question token cross to the browser.
            result = dict(prompt=result['prompt'],options=[o['label'] for o in result['options']], token=result['token'])
        return dict(message='' if op=='preview' else result, token=next_token)


class Handler(BaseHTTPRequestHandler):
    server_version = 'MIXIE'

    def log_message(self, *args):
        pass  # Review outcomes go into the current run transcript.

    def reply(self, status, kind, data):
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def local(self):
        return self.headers.get('Host','') == urlsplit(self.server.desk.origin).netloc

    def do_GET(self):
        if not self.local() or self.path not in ASSETS:
            return self.reply(404,'text/plain',b'Not found')
        name, kind = ASSETS[self.path]
        self.reply(200,kind,Path(__file__).with_name(name).read_bytes())

    def do_POST(self):
        desk = self.server.desk
        if (not self.local() or self.path not in ('/api', '/artwork') or self.headers.get('Origin') != desk.origin
                or not hmac.compare_digest(self.headers.get('X-Mixie-Key','').encode(),desk.secret.encode())):
            return self.reply(403,'text/plain',b'Open Review from MIXIE.')
        try:
            size = int(self.headers.get('Content-Length','0'))
            if self.path == '/artwork':
                if self.headers.get_content_type() != 'application/octet-stream' or not 0 < size <= 20_000_000:
                    raise ValueError('Choose an album image under 20 MB.')
                raw = self.rfile.read(size)
                with desk.lock:
                    reply = desk.set_cover(self.headers.get('X-Mixie-Album'), self.headers.get('X-Mixie-Revision'), raw)
                return self.reply(200, 'application/json', json.dumps(reply).encode())
            if self.headers.get_content_type() != 'application/json' or not 0 < size <= 4_000_000:
                raise ValueError('Invalid review request.')
            data = json.loads(self.rfile.read(size))
            if not isinstance(data,dict):
                raise ValueError('Invalid review request.')
            with desk.lock:
                result = desk.handle(data)
            if isinstance(result,bytes):
                kind = 'image/png' if result.startswith(b'\x89PNG') else 'image/jpeg'
                return self.reply(200,kind,result)
            self.reply(200,'application/json',json.dumps(result,ensure_ascii=False).encode())
        except (ValueError, OSError, RuntimeError, TypeError, KeyError, IndexError) as error:
            self.reply(409,'application/json',json.dumps({'error':str(error)}).encode())
        except Exception as error:
            import traceback
            desk.notify('Review', 'Unexpected error', ''.join(traceback.format_exception_only(type(error),error)).strip(), None)
            self.reply(500,'application/json',b'{"error":"Review could not finish. See Copy full run for the error."}')
