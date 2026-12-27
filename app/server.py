"""Text to Audiobook: local-first UI + authenticated TTS/async APIs, standard-library HTTP server."""
from pathlib import Path
import argparse
import hmac
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from core import HOME, Settings, Jobs, split_book, IdempotencyConflict

VERSION = '0.1.0'
ACTIVE = {'queued', 'running', 'pausing', 'cancelling', 'merging'}
WAIT_SECONDS = 600

class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

class Handler(BaseHTTPRequestHandler):
    timeout = 60
    server_version = 'TextToAudiobook/' + VERSION

    def log_message(self, format, *args):
        # Do not log full URLs, query tokens, input books, keys or cloud responses.
        pass

    def send_json(self, code, value, extra=None):
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, p, download=False):
        size = p.stat().st_size
        start, end, code = 0, size - 1, 200
        rg = self.headers.get('Range', '')
        if 'Range' in self.headers:
            invalid = {'Content-Range': f'bytes */{size}'}
            if len(self.headers.get_all('Range')) != 1 or not re.fullmatch(
                    r'bytes=(?:[0-9]{1,20}-[0-9]{0,20}|-[0-9]{1,20})', rg):
                self.send_json(416, {'error': '无效Range'}, invalid)
                return
            spec = rg[6:].split('-', 1)
            if spec[0]:
                start = int(spec[0])
                end = min(end, int(spec[1])) if spec[1] else end
            else:
                start = max(0, size - int(spec[1]))
            if start > end or start < 0:
                self.send_json(416, {'error': '无效Range'}, invalid)
                return
            code = 206
        self.send_response(code)
        self.send_header('Content-Type', mimetypes.guess_type(p.name)[0] or 'application/octet-stream')
        self.send_header('Content-Length', str(end - start + 1))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'no-store' if 'jobs' in p.parts else 'no-cache')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if code == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        if download:
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + urllib.parse.quote(p.name))
        self.end_headers()
        with p.open('rb') as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                data = f.read(min(262144, remaining))
                if not data:
                    break
                self.wfile.write(data)
                remaining -= len(data)

    def credentials(self):
        supplied = self.headers.get('Authorization', '')
        token = supplied[7:] if supplied.startswith('Bearer ') else ''
        bearer = bool(token)
        if not token:
            try:
                c = cookies.SimpleCookie(self.headers.get('Cookie', ''))
                token = c['suisen_session'].value if 'suisen_session' in c else ''
            except cookies.CookieError:
                token = ''
        return bearer, bool(token) and hmac.compare_digest(token.encode(), self.server.settings.get('token').encode())

    def read_body(self):
        length = int(self.headers.get('Content-Length', '0'))
        if length < 0 or length > 24 * 1024 * 1024:
            raise ValueError('请求体超过24MB，请分卷导入')
        raw = self.rfile.read(length)
        value = json.loads(raw.decode('utf-8')) if raw else {}
        if not isinstance(value, dict):
            raise ValueError('JSON body must be an object')
        return value

    def do_GET(self):
        self.dispatch('GET')

    def do_DELETE(self):
        self.dispatch('DELETE')

    def do_POST(self):
        self.dispatch('POST')

    def dispatch(self, method):
        try:
            if 'Transfer-Encoding' in self.headers:
                self.close_connection = True
                self.send_json(411, {'error': '需要Content-Length'})
                return
            self.route(method)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except KeyError:
            self.send_json(404, {'error': '记录不存在'})
        except IdempotencyConflict as e:
            self.send_json(409, {'error': str(e)})
        except ValueError as e:
            self.send_json(400, {'error': str(e)[:400]})
        except Exception:
            self.send_json(500, {'error': '内部服务错误'})

    def route(self, method):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        settings, jobs = self.server.settings, self.server.jobs
        # The login shell is public. Every data/config/audio/API route requires a token.
        if method == 'GET' and path in ('/', '/index.html', '/app.js', '/style.css'):
            self.send_file(HOME / 'web' / ('index.html' if path == '/' else path[1:]))
            return
        bearer, valid = self.credentials()
        if not (bearer and valid) or path == '/api/session':
            if method == 'GET' and path in ('/prepare', '/tts', '/v1/audio/speech') and valid:
                self.send_json(403, {'error': '需要Bearer鉴权'})
                return
            # Cookie-authenticated management must be same-origin (no permissive CORS).
            origin = self.headers.get('Origin')
            scheme = 'https' if self.headers.get('X-Forwarded-Proto') == 'https' else 'http'
            if origin and origin != scheme + '://' + self.headers.get('Host', ''):
                self.send_json(403, {'error': '不允许跨站请求；接口调用请使用Bearer鉴权'})
                return
        if method == 'POST' and path == '/api/session':
            p = self.read_body()
            if not hmac.compare_digest(str(p.get('token', '')).encode(), settings.get('token').encode()):
                self.send_json(401, {'error': '访问令牌不正确'})
                return
            secure = '; Secure' if self.headers.get('X-Forwarded-Proto') == 'https' else ''
            cookie = 'suisen_session=' + settings.get('token') + '; Path=/; HttpOnly; SameSite=Strict; Max-Age=604800' + secure
            self.send_json(200, {'ok': True}, {'Set-Cookie': cookie})
            return
        if not valid:
            self.send_json(401, {'error': '请使用访问令牌登录，或发送 Authorization: Bearer TOKEN'})
            return
        if method == 'GET' and path == '/health':
            alive = jobs.thread.is_alive()
            self.send_json(200 if alive else 503, {'status': 'ok' if alive else 'offline', 'version': VERSION, 'engine': jobs.adapter.active_info})
        elif method == 'GET' and path == '/api/config':
            info = settings.public()
            info['active_network'] = {'host': self.server.server_address[0], 'port': self.server.server_address[1]}
            info['engine'] = jobs.adapter.active_info
            info['version'] = VERSION
            self.send_json(200, info)
        elif method == 'POST' and path == '/api/profiles':
            self.send_json(200, settings.save_profile(self.read_body()))
        elif method == 'POST' and path == '/api/settings':
            settings.update(self.read_body())
            self.send_json(200, {'ok': True, 'message': '已保存；网络设置需点击重启服务后生效'})
        elif method == 'GET' and path == '/api/jobs':
            self.send_json(200, jobs.list())
        elif method == 'POST' and path == '/api/split':
            p = self.read_body()
            chunks = split_book(str(p.get('text', '')), p.get('chunk_chars', 180))
            self.send_json(200, {'total': len(chunks), 'chapters': len({c['chapter'] for c in chunks}),
                                 'samples': [c['text'][:100] for c in chunks[:4]]})
        elif method == 'POST' and path in ('/api/jobs', '/prepare'):
            j = jobs.create(self.read_body(), key=self.headers.get('Idempotency-Key'))
            self.send_json(202, {'job_id': j['id'], **j}, {'Location': '/api/jobs/' + j['id']})
        elif method == 'GET' and path == '/prepare':
            j = jobs.create({'text': query.get('text', ''), 'language': query.get('language', 'zh'), 'kind': 'preview'})
            self.send_json(202, {'job_id': j['id'], **j})
        elif method == 'DELETE' and re.fullmatch(r'/api/jobs/[a-f0-9]{32}', path):
            jobs.delete(path.split('/')[-1])
            self.send_json(200, {'ok': True})
        elif method == 'POST' and re.fullmatch(r'/api/jobs/[a-f0-9]{32}/(?:pause|resume|cancel)', path):
            _, _, _, id, action = path.split('/')
            self.send_json(200, jobs.control(id, action))
        elif method == 'GET' and re.fullmatch(r'/api/jobs/[a-f0-9]{32}', path):
            id = path.split('/')[3]
            self.send_json(200, jobs.snapshot(id))
        elif method == 'GET' and path == '/status':
            j = jobs.snapshot(query.get('id') or query.get('job_id'))
            self.send_json(200, {**j, 'ready': j['status'] == 'completed', 'audio_url': '/audio?id=' + j['id']})
        elif method == 'GET' and path == '/audio':
            j = jobs.snapshot(query.get('id') or query.get('job_id'))
            if j['status'] != 'completed':
                self.send_json(409, {'error': '音频尚未完成', 'status': j['status']})
                return
            self.send_file(jobs.root / j['id'] / j['outputs'][0])
        elif method == 'GET' and path.startswith('/files/'):
            parts = path.split('/')
            if len(parts) != 4:
                raise ValueError('无效文件路径')
            id, name = parts[2], urllib.parse.unquote(parts[3])
            j = jobs.snapshot(id)
            allowed = j['outputs'] + (['有声书.zip'] if j['status'] == 'completed' else [])
            if name not in allowed:
                raise KeyError(name)
            self.send_file(jobs.root / id / name, query.get('download') == '1')
        elif path in ('/tts', '/v1/audio/speech') and method in ('GET', 'POST'):
            p = query if method == 'GET' else self.read_body()
            requested = p.get('profile_id') or p.get('model') or settings.get('default_profile')
            if p.get('response_format', 'wav') != 'wav':
                raise ValueError('本软件兼容接口当前输出WAV；response_format请设为wav')
            j = jobs.create({'text': p.get('input') or p.get('text', ''), 'profile_id': requested,
                             'language': p.get('language', 'zh'), 'kind': 'preview',
                             'instruct': p.get('instructions', ''), 'gap_ms': 0})
            deadline = time.monotonic() + WAIT_SECONDS
            while jobs.snapshot(j['id'])['status'] in ACTIVE and time.monotonic() < deadline:
                time.sleep(.1)
            result = jobs.snapshot(j['id'])
            if result['status'] == 'completed':
                if len(result['outputs']) != 1:
                    self.send_json(409, {'error': '请求产生多章音频，请使用异步jobs接口', 'job_id': j['id']})
                else:
                    self.send_file(jobs.root / j['id'] / result['outputs'][0])
            else:
                self.send_json(504 if result['status'] in ACTIVE else 502,
                               {'error': result['error'] or '合成尚未完成，可继续查询status', 'job_id': j['id']})
        elif method == 'GET' and path == '/v1/models':
            self.send_json(200, {'object': 'list', 'data': [{'id': p['id'], 'object': 'model', 'owned_by': 'local'}
                           for p in settings.get('profiles') if p['kind'] != 'translation']})
        elif method == 'POST' and path in ('/api/restart', '/api/shutdown'):
            if self.client_address[0] not in ('127.0.0.1', '::1'):
                self.send_json(403, {'error': '请在服务电脑上重启或停止软件'})
                return
            self.server.restart = path == '/api/restart'
            self.send_json(200, {'ok': True, 'network': settings.get('network')})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self.send_json(404, {'error': '接口不存在'})

def lock_data(data):
    data.mkdir(parents=True, exist_ok=True)
    handle = (data / '.server.lock').open('a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError('数据目录已被占用') from exc
    return handle


def main():
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, 'reconfigure'):
            output.reconfigure(encoding='utf-8', errors='replace')
    ap = argparse.ArgumentParser()
    ap.add_argument('--open', action='store_true', help='在浏览器打开前端')
    ap.add_argument('--data-dir', type=Path, help='隔离的数据目录，默认软件/data')
    ap.add_argument('--port', type=int, help='仅本次启动覆盖端口')
    args = ap.parse_args()
    data = (args.data_dir or HOME / 'data').resolve()
    with lock_data(data):
        serve(args, Settings(data))


def serve(args, settings):
    previous = None
    os.environ['SUISEN_LOG_DIR'] = str(settings.data / 'logs')
    jobs = Jobs(settings)
    try:
        while True:
            net = settings.get('network')
            try:
                server = Server((net['host'], net['port'] if args.port is None else args.port), Handler)
            except OSError:
                if previous is None:
                    raise
                server = Server(previous, Handler)
                settings.update({'network': {'host': previous[0], 'port': previous[1]}})
                print('绑定失败，已恢复原监听地址', flush=True)
            previous = server.server_address
            server.settings, server.jobs, server.restart = settings, jobs, False
            url = f'http://127.0.0.1:{server.server_port}/'
            print('\n文本转有声书 ' + VERSION, flush=True)
            print('软件：' + str(HOME), flush=True)
            print('界面：' + url, flush=True)
            print('访问令牌：' + settings.get('token'), flush=True)
            print('监听：' + str(server.server_address) + '；关闭此窗口可停止服务。', flush=True)
            print('本地模型首次生成时加载；未加载不代表正在CPU推理。', flush=True)
            if args.open:
                webbrowser.open(url + '#token=' + settings.get('token'))
            try:
                server.serve_forever(poll_interval=.3)
            finally:
                server.server_close()
            if not server.restart:
                break
            args.port = None
    except KeyboardInterrupt:
        pass
    finally:
        jobs.shutdown()

if __name__ == '__main__':
    main()
