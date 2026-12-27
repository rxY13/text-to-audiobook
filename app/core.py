"""Persistent, sentence-sized jobs. Pause/restart resumes completed audio, never a whole-book context."""
from pathlib import Path
import copy
import hashlib
import itertools
import json
import logging
import queue
import shutil
import re
import secrets
import threading
import time
import uuid
from urllib.parse import urlsplit
import wave
import zipfile
from adapters import Adapters, validate_api_key, decoration_only

HOME = Path(__file__).resolve().parents[1]
DATA = HOME / 'data'

def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        for attempt in range(4):
            try:
                temp.replace(path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(.025 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)

def integer(value, default):
    try:
        return default if value is None else int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('需要整数参数') from None


def public_profile(p):
    result = copy.deepcopy(p)
    result['has_key'] = bool(result.pop('api_key', ''))
    return result


class IdempotencyConflict(ValueError):
    """One logical submission key must always identify the same payload."""


class Settings:
    def __init__(self, data=DATA):
        self.data = data
        self.path = data / 'settings.json'
        self.lock = threading.RLock()
        if self.path.exists():
            self.value = json.loads(self.path.read_text('utf-8'))
        else:
            self.value = {'network': {'host': '127.0.0.1', 'port': 8796},
                          'token': secrets.token_urlsafe(32), 'default_profile': 'demo-tone',
                          'profiles': [{'id': 'demo-tone', 'name': '离线演示 · 提示音（非人声）', 'kind': 'demo'}]}
            write_json(self.path, self.value)

    def get(self, key):
        with self.lock:
            return copy.deepcopy(self.value[key])

    def public(self):
        with self.lock:
            return {'network': dict(self.value['network']), 'default_profile': self.value['default_profile'],
                    'profiles': [public_profile(p) for p in self.value['profiles']],
                    'software_dir': str(HOME), 'data_dir': str(self.data)}

    def profile(self, id):
        with self.lock:
            for p in self.value['profiles']:
                if p['id'] == id:
                    return copy.deepcopy(p)
        raise ValueError('模型连接不存在，请重新选择')

    def save_profile(self, p):
        with self.lock:
            old = next((x for x in self.value['profiles'] if x['id'] == p.get('id')), {})
            if old.get('kind') == 'demo':
                raise ValueError('内置演示连接只读，请另建真实语音连接')
            kind = p.get('kind')
            if kind not in ('bundle', 'openai', 'http', 'translation'):
                raise ValueError('不支持的连接类型')
            clean = {k: p[k] for k in ('id', 'name', 'kind', 'base_dir', 'voice_dir', 'speaker_id', 'acceleration',
                                     'url', 'model', 'voice', 'timeout', 'template', 'extra') if k in p}
            clean['id'] = old.get('id', uuid.uuid4().hex[:12])
            clean['name'] = str(p.get('name', '')).strip()[:100] or '未命名连接'
            if 'url' in clean and (not isinstance(clean['url'], str) or urlsplit(clean['url']).username is not None):
                raise ValueError('接口地址不能包含凭据')
            if kind == 'bundle':
                if not p.get('base_dir') or not p.get('voice_dir'):
                    raise ValueError('请选择基础模型和训练模型目录')
                if p.get('acceleration', 'DML') not in ('DML', 'CPU'):
                    raise ValueError('加速模式无效')
                clean['speaker_id'] = integer(p.get('speaker_id'), 3000)
            else:
                if not str(p.get('url', '')).startswith(('http://', 'https://')):
                    raise ValueError('请输入完整的HTTP(S)接口地址')
                clean['timeout'] = max(5, min(1800, integer(p.get('timeout'), 180)))
                if not isinstance(p.get('extra', {}), dict) or not isinstance(p.get('template', {}), dict):
                    raise ValueError('附加参数与请求模板必须是JSON对象')
                if kind in ('openai', 'translation') and not p.get('model'):
                    raise ValueError('请输入模型名称')
            # Never forward a stored key to a newly entered endpoint.
            keep_key = old.get('url') == clean.get('url') and old.get('kind') == kind
            clean['api_key'] = '' if p.get('clear_key') else (p.get('api_key') or (old.get('api_key', '') if keep_key else ''))
            validate_api_key(clean['api_key'])
            self.value['profiles'] = [clean if x['id'] == clean['id'] else x for x in self.value['profiles']]
            if not old:
                self.value['profiles'].append(clean)
            write_json(self.path, self.value)
            return public_profile(clean)

    def update(self, p):
        with self.lock:
            network = p.get('network', self.value['network'])
            if not isinstance(network, dict) or network.get('host') not in ('127.0.0.1', '0.0.0.0'):
                raise ValueError('监听地址请选择仅本机或局域网')
            port = integer(network.get('port'), 0)
            if not 1024 <= port <= 65535:
                raise ValueError('端口范围为1024–65535')
            default = p.get('default_profile', self.value['default_profile'])
            if self.profile(default)['kind'] == 'translation':
                raise ValueError('默认朗读接口不能使用翻译模型')
            self.value['network'] = {'host': network['host'], 'port': port}
            self.value['default_profile'] = default
            write_json(self.path, self.value)

CHAPTER = re.compile(
    r'^(?:#{1,6}\s+)?(?:第[零〇一二三四五六七八九十百千万两\d]+[章节卷回部話]|'
    r'(?:chapter|part)\s+\d+|[序终尾]章|楔子|序幕|尾声|番外)(?:[\s:：、—-][^，。！？!?]{0,80})?$', re.I)

def split_book(text, limit=180):
    """No content filtering: headings become chapter boundaries and are also spoken."""
    limit = max(40, min(400, integer(limit, 180)))
    chunks, chapter, title = [], 0, '正文'
    for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        line = re.sub(r'^[\s\ufeff\u200b\u2060]+|[\s\ufeff\u200b\u2060]+$', '', line)
        if not line:
            continue
        if CHAPTER.match(line):
            chapter += 1
            title = line[:90]
        sentences = re.findall(r'[^。！？!?；;]*[。！？!?；;]+[”’」』]*|[^。！？!?；;]+', line)
        pieces = (part for sentence in sentences for part in re.split(r'(?<=[.,] )', sentence))
        pending = ''
        for piece in pieces:
            if pending and len(pending) + len(piece) > limit:
                chunks.append({'text': pending, 'chapter': chapter, 'title': title})
                pending = ''
            offset = 0
            while len(piece) - offset > limit:
                # Prefer a nearby comma; if none, hard split without losing any text.
                cut = max(piece.rfind(c, offset, offset + limit) for c in ('，', '、', ' '))
                cut = cut + 1 if cut >= offset + limit // 2 else offset + limit
                chunks.append({'text': piece[offset:cut], 'chapter': chapter, 'title': title})
                offset = cut
            pending += piece[offset:]
        if pending:
            chunks.append({'text': pending, 'chapter': chapter, 'title': title})
    return chunks

def wav_frames(p):
    try:
        with wave.open(str(p), 'rb') as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 24000):
                raise ValueError('音频格式不匹配，不能合并')
            # The header alone may advertise frames lost during an interrupted write.
            frames = w.getnframes()
            if frames:
                w.setpos(frames - 1)
            if not frames or len(w.readframes(1)) != 2:
                raise ValueError('音频段为空或不完整，不能继续合并')
            return frames
    except (wave.Error, EOFError):
        raise ValueError('音频段格式错误或文件头不完整，不能继续合并') from None

class Jobs:
    def __init__(self, settings, start=True):
        self.settings = settings
        self.root = settings.data / 'jobs'
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.adapter = Adapters()
        self.queue = queue.PriorityQueue()
        self.pending = set()
        self.counter = itertools.count()
        self.jobs = {}
        self.submissions = {}
        self.stop = threading.Event()
        for path in self.root.glob('*/job.json'):
            try:
                j = json.loads(path.read_text('utf-8'))
                if j['id'] != path.parent.name:
                    continue
                if j['status'] != 'completed':
                    j['chunks'] = json.loads((path.parent / 'chunks.json').read_text('utf-8'))
                if j['status'] in ('queued', 'running', 'pausing', 'cancelling', 'merging'):
                    j['status'], j['error'] = 'paused', '软件重启，已保留完成段落；点击继续即可'
                    write_json(path, {k: v for k, v in j.items() if k != 'chunks'})
                self.jobs[j['id']] = j
                if j.get('submission'):
                    self.submissions[j['submission']['key']] = j['id']
            except (ValueError, KeyError, FileNotFoundError):
                continue
        if start:
            self.thread = threading.Thread(target=self.worker, daemon=True, name='synthesis-queue')
            self.thread.start()

    def public(self, j):
        with self.lock:
            return {k: copy.deepcopy(v) for k, v in j.items()
                    if k not in ('chunks', 'profile', 'translator', 'submission')}

    def snapshot(self, id):
        with self.lock:
            return self.public(self.jobs[id])

    def list(self):
        with self.lock:
            return [self.public(j) for j in sorted(self.jobs.values(), key=lambda x: x['created'], reverse=True)]

    def persist(self, j):
        with self.lock:
            j['updated'] = time.time()
            write_json(self.root / j['id'] / 'job.json', {k: v for k, v in j.items() if k != 'chunks'})

    def create(self, payload, key=None):
        """Single-process idempotency: persist hashes with the job before queueing."""
        if key is None:
            return self._create(payload)
        if not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', key):
            raise ValueError('Idempotency-Key: use 1–128 letters, digits or . _ : -')
        canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        submission = {'key': hashlib.sha256(key.encode()).hexdigest(),
                      'body': hashlib.sha256(canonical.encode()).hexdigest()}
        with self.lock:
            previous = self.submissions.get(submission['key'])
            if previous:
                job = self.jobs[previous]
                if job['submission']['body'] != submission['body']:
                    raise IdempotencyConflict('此提交键已用于不同请求，请换用新的 Idempotency-Key')
                return self.public(job)
        return self._create(payload, submission)

    def _create(self, payload, submission=None):
        text = payload.get('text', '')
        if not isinstance(text, str):
            raise ValueError('正文必须是字符串')
        text = text.strip()
        if not text or len(text) > 5_000_000:
            raise ValueError('请输入文本（单任务最多500万字，可分卷导入）')
        kind = payload.get('kind', 'preview')
        if kind not in ('preview', 'book'):
            raise ValueError('任务类型无效')
        if kind == 'preview' and len(text) > 3000:
            raise ValueError('短文试听最多3000字，长文本请使用有声书')
        language = payload.get('language', 'zh')
        if language not in ('zh', 'ja', 'en'):
            raise ValueError('语言请选择zh、ja或en')
        profile = self.settings.profile(payload.get('profile_id') or self.settings.get('default_profile'))
        if profile['kind'] == 'translation':
            raise ValueError('请选择语音模型，不是翻译模型')
        translator = None
        if payload.get('translate'):
            translator = self.settings.profile(payload.get('translator_id'))
            if translator['kind'] != 'translation':
                raise ValueError('请选择翻译连接；不开启翻译可直接朗读原文')
        chunks = split_book(text, payload.get('chunk_chars', 180))
        if not chunks:
            raise ValueError('没有可朗读的正文')
        id = uuid.uuid4().hex
        now = time.time()
        for p in (profile, translator):
            if p:
                p.pop('api_key', None)
        j = {'id': id, 'title': str(payload.get('title') or ('短文试听' if kind == 'preview' else '未命名有声书'))[:100],
             'kind': kind, 'profile': profile, 'profile_name': profile['name'], 'translator': translator,
             'language': language, 'instruct': str(payload.get('instruct', ''))[:1500],
             'gap_ms': max(0, min(3000, integer(payload.get('gap_ms'), 250))),
             'created': now, 'updated': now, 'status': 'queued', 'total': len(chunks), 'done': 0,
             'chars': len(text), 'chunks': chunks, 'error': '', 'outputs': [], 'seconds': 0,
             'current_text': '', 'translated': bool(translator)}
        folder = self.root / id
        with self.lock:
            # Two requests may have split the same book concurrently; only one may commit.
            if submission:
                previous = self.submissions.get(submission['key'])
                if previous:
                    existing = self.jobs[previous]
                    if existing['submission']['body'] != submission['body']:
                        raise IdempotencyConflict('此提交键已用于不同请求')
                    return self.public(existing)
                j['submission'] = submission
            folder.mkdir()
            try:
                (folder / 'source.txt').write_text(text, encoding='utf-8', newline='')
                write_json(folder / 'chunks.json', chunks)
                self.persist(j)
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            self.jobs[id] = j
            if submission:
                self.submissions[submission['key']] = id
            self.enqueue(j)
        return self.public(j)

    def enqueue(self, j):
        # Called under self.lock. A paused or cancelled job can still have a
        # pending queue entry when resumed. Keep its place instead of adding one.
        if j['id'] in self.pending:
            return
        self.pending.add(j['id'])
        self.queue.put((0 if j['kind'] == 'preview' else 1, next(self.counter), j['id']))

    def delete(self, id):
        with self.lock:
            job = self.jobs[id]
            if job['status'] not in ('paused', 'cancelled', 'failed', 'completed'):
                raise ValueError('请先暂停或取消任务')
            folder = self.root / id
            removed = self.root.parent / ('.deleted-' + id)
            folder.rename(removed)
            del self.jobs[id]
            if job.get('submission'):
                self.submissions.pop(job['submission']['key'], None)
        shutil.rmtree(removed)

    def control(self, id, action):
        with self.lock:
            j = self.jobs[id]
            if action == 'resume' and j['status'] in ('paused', 'failed', 'cancelled'):
                for i in range(j['done']):
                    p = self.root / id / f'{i:06d}.wav'
                    if not p.is_file():
                        raise ValueError('完成段文件缺失，请新建任务以免产生缺音')
                    wav_frames(p)
                j['status'], j['error'] = 'queued', ''
                self.enqueue(j)
            elif action == 'pause' and j['status'] in ('running', 'queued'):
                j['status'] = 'pausing' if j['status'] == 'running' else 'paused'
            elif action == 'cancel' and j['status'] not in ('completed', 'cancelled', 'merging'):
                j['status'] = 'cancelling' if j['status'] in ('running', 'pausing', 'cancelling') else 'cancelled'
            else:
                raise ValueError('当前任务状态不支持此操作')
            self.persist(j)
            return self.public(j)

    def keyed_profile(self, snapshot):
        p = dict(snapshot)
        current = self.settings.profile(p['id'])
        if p.get('url') != current.get('url') or p['kind'] != current['kind']:
            raise ValueError('任务创建后的连接地址或类型已改变，请恢复原连接或新建任务')
        p['api_key'] = current.get('api_key', '')
        return p

    def worker(self):
        while not self.stop.is_set():
            try:
                _, _, id = self.queue.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                with self.lock:
                    self.pending.discard(id)
                    j = self.jobs.get(id)
                    if not j or j['status'] != 'queued':
                        continue
                    j['status'] = 'running'
                    self.persist(j)
                folder = self.root / id
                i = j['done']
                if i < j['total']:
                    chunk = j['chunks'][i]
                    text = chunk['text']
                    with self.lock:
                        j['current_text'] = text[:200]
                        self.persist(j)
                    translated = folder / f'{i:06d}.translated.txt'
                    if j['translator'] and not decoration_only(text):
                        if translated.exists():
                            text = translated.read_text('utf-8')
                        else:
                            text = self.adapter.translate(text, j['language'], self.keyed_profile(j['translator']))
                            translated.write_text(text, encoding='utf-8')
                    output = folder / f'{i:06d}.wav'
                    temp = folder / f'{i:06d}.partial.wav'
                    meta = self.adapter.synthesize(self.keyed_profile(j['profile']), text, j['language'], temp, j['instruct'])
                    frames = wav_frames(temp)
                    temp.replace(output)
                    write_json(folder / f'{i:06d}.json', {'index': i, 'original_text': chunk['text'], **meta})
                    with self.lock:
                        j['done'] += 1
                        j['seconds'] = round(j['seconds'] + frames / 24000, 3)
                        j['last_result'] = meta
                        self.persist(j)
                merge_now = False
                with self.lock:
                    if j['status'] in ('pausing', 'cancelling') or self.stop.is_set():
                        j['status'] = 'cancelled' if j['status'] == 'cancelling' else 'paused'
                    elif j['done'] < j['total']:
                        j['status'] = 'queued'
                        self.enqueue(j)  # Short preview jobs can run between book segments.
                    else:
                        j['status'] = 'merging'
                        merge_now = True
                    self.persist(j)
                if merge_now:
                    self.merge(j)
                    with self.lock:
                        j['status'], j['current_text'] = 'completed', ''
                        self.persist(j)
                        j.pop('chunks', None)
            except Exception as e:
                with self.lock:
                    if j['status'] == 'cancelling':
                        j['status'], j['error'] = 'cancelled', ''
                    else:
                        j['status'], j['error'] = 'failed', str(e)[:500]
                    try:
                        self.persist(j)
                    except OSError:
                        logging.exception('Could not save failed job %s', id)
            finally:
                self.queue.task_done()

    def merge(self, j):
        folder = self.root / j['id']
        total_frames = 0
        width = max(3, len(str(j['total'])))
        outputs, out, frames, current_chapter = [], None, 0, None
        try:
            for i, chunk in enumerate(j['chunks']):
                source = folder / f'{i:06d}.wav'
                count = wav_frames(source)
                if out is None or chunk['chapter'] != current_chapter or frames + count + 72000 > 24000 * 60 * 80:
                    if out:
                        out.close()
                        part.replace(folder / outputs[-1])
                    current_chapter = chunk['chapter']
                    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', chunk['title'])[:60].rstrip(' .') or '正文'
                    name = f'{len(outputs) + 1:0{width}d}_{clean}.wav'
                    outputs.append(name)
                    part = folder / (name + '.part')
                    out = wave.open(str(part), 'wb')
                    out.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
                    frames = 0
                with wave.open(str(source), 'rb') as src:
                    while data := src.readframes(65536):
                        out.writeframesraw(data)
                if j['gap_ms']:
                    gap = round(24000 * j['gap_ms'] / 1000)
                    out.writeframesraw(bytes(gap * 2))
                    count += gap
                frames += count
                total_frames += count
        finally:
            if out:
                out.close()
        part.replace(folder / outputs[-1])
        # ZIP64 and chapter-sized WAVs avoid the RIFF 4GB limit of full novels.
        archive = folder / '有声书.zip.part'
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_STORED, allowZip64=True) as z:
            for name in outputs:
                z.write(folder / name, name)
            z.write(folder / 'source.txt', '原文.txt')
            for p in sorted(folder.glob('*.translated.txt')):
                z.write(p, '译文/' + p.name)
        archive.replace(folder / '有声书.zip')
        with self.lock:
            j['outputs'] = outputs
            j['seconds'] = total_frames / 24000

    def shutdown(self):
        self.stop.set()
        if hasattr(self, 'thread'):
            self.thread.join(timeout=200)
        self.adapter.close()
