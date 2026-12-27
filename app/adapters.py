"""Pluggable local bundles and HTTP adapters. No training/framework dependency."""
from pathlib import Path
import array
import io
import json
import logging
import math
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import wave

HOME = Path(__file__).resolve().parents[1]
PAIRS = {'“': '”', '‘': '’', '「': '」', '『': '』'}
BOUNDARY = '\ufeff\u200b\u2060'
DECORATION = frozenset('-*_=#＊※★☆◆◇…⋯—–.,，。!！?？:：;；、~～“”‘’「」『』（）()【】[]《》〈〉{}｛｝\'"')

def normalize_text(text, language):
    if language == 'ja':
        return text.replace('兄さん', 'にいさん')
    if language != 'zh':
        return text
    while True:
        cleaned = text.strip().strip(BOUNDARY).strip()
        if cleaned == text:
            break
        text = cleaned
    def ordered(value):
        stack, pairs, unmatched, malformed = [], {}, set(), False
        for i, c in enumerate(value):
            if c in PAIRS:
                stack.append((i, c))
            elif c in PAIRS.values():
                if stack and PAIRS[stack[-1][1]] == c:
                    start, _ = stack.pop()
                    pairs[start] = i
                else:
                    unmatched.add(i)
                    malformed = malformed or bool(stack)
        return pairs, unmatched, malformed
    while text and text[0] in PAIRS:
        pairs, _, malformed = ordered(text)
        if malformed:
            break
        closing = pairs.get(0)
        if closing == len(text) - 1:
            text = text[1:-1].strip()
        elif closing is None:
            text = text[1:].lstrip()
        else:
            break
    while text and text[-1] in PAIRS.values():
        _, unmatched, malformed = ordered(text)
        stem = text[:-1].rstrip()
        if malformed or len(text) - 1 not in unmatched or not stem or stem[-1] not in '。！？!?…⋯.':
            break
        text = stem
    return text

def decoration_only(text):
    return all(c.isspace() or c in DECORATION or unicodedata.category(c) == 'Cf' for c in text)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    # A configured provider must not redirect a request with a Bearer header.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_api_key(key):
    # http.client can include the full invalid header in its exception message.
    if not isinstance(key, str) or not re.fullmatch(r'[!-~]*', key):
        raise ValueError('API 密钥只能包含可见 ASCII 字符，请检查空格和换行')


def request_json(url, body, key='', timeout=180):
    validate_api_key(key)
    if not url.startswith(('http://', 'https://')):
        raise ValueError('接口地址必须以 http:// 或 https:// 开头')
    headers = {'Content-Type': 'application/json', 'User-Agent': 'TextToAudiobook/0.1'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    req = urllib.request.Request(url, json.dumps(body, ensure_ascii=False).encode(), headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as r:
            data = r.read(128 * 1024 * 1024 + 1)
            if len(data) > 128 * 1024 * 1024:
                raise ValueError('单段响应超过128MB，请缩短分段')
            return data
    except urllib.error.HTTPError as e:
        e.close()
        # Never echo credentials/provider response bodies into client-visible errors.
        raise RuntimeError(f'上游接口返回 HTTP {e.code}，请检查模型名、密钥与接口地址') from None

    except urllib.error.URLError:
        raise RuntimeError('无法连接上游接口') from None


def fill_template(value, fields):
    if isinstance(value, dict):
        return {k: fill_template(v, fields) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_template(v, fields) for v in value]
    if isinstance(value, str):
        return re.sub(r'\{(text|language|voice|model|instruct)\}',
                      lambda match: str(fields[match.group(1)]), value)
    return value


def demo_wav(text, path):
    """A short test signal, not a synthetic voice. No network, assets or third-party modules."""
    samples = array.array('h')
    for char in text[:8]:
        frequency = 330 + (ord(char) % 7) * 44
        for n in range(1440):
            envelope = math.sin(math.pi * n / 1440) ** 2
            samples.append(round(2800 * envelope * math.sin(2 * math.pi * frequency * n / 24000)))
    if sys.byteorder == 'big':
        samples.byteswap()
    with wave.open(str(path), 'wb') as f:
        f.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        f.writeframes(samples.tobytes())

def canonical_wav(data, path):
    """Normalize all adapters to PCM16 mono 24k, so long books can be merged."""
    import numpy as np
    import soundfile as sf
    try:
        audio, rate = sf.read(io.BytesIO(data), dtype='float32', always_2d=True)
    except Exception:
        raise ValueError('接口未返回可解码音频；请请求WAV/FLAC/MP3，而不是JSON或裸PCM') from None
    if len(audio) == 0 or not np.isfinite(audio).all():
        raise ValueError('接口返回空音频或非法采样值')
    audio = audio.mean(axis=1)
    if rate != 24000:
        n = max(1, round(len(audio) * 24000 / rate))
        audio = np.interp(np.arange(n) * rate / 24000, np.arange(len(audio)), audio).astype(np.float32)
    sf.write(str(path), np.clip(audio, -1, 1), 24000, subtype='PCM_16', format='WAV')

class LocalRenderer:
    def __init__(self, profile):
        vendor = str(HOME / 'vendor')
        if vendor not in sys.path:
            sys.path.insert(0, vendor)
        try:
            from qwen3_tts_gguf.inference import TTSEngine, TTSConfig
        except ImportError as exc:
            raise RuntimeError('本地引擎需单独安装，参见 docs/providers.md；也可使用 HTTP 连接或演示模式。') from exc
        from qwen3_tts_gguf import logger
        def resolve(value):
            p = Path(value).expanduser()
            return (HOME / p).resolve() if not p.is_absolute() else p.resolve()
        base, voice = resolve(profile['base_dir']), resolve(profile['voice_dir'])
        bp, vp = json.loads((base / 'pack.json').read_text('utf-8')), json.loads((voice / 'pack.json').read_text('utf-8'))
        if vp.get('base_id') != bp.get('id') or vp.get('kind') != 'custom_voice':
            raise ValueError('基础模型与训练模型不匹配，或不是CustomVoice推理包')
        for name in ('qwen3_tts_talker.q5_k.gguf', 'qwen3_tts_predictor.q8_0.gguf',
                     'embeddings/text_embedding_projected.npy', 'embeddings/codec_embedding_0.npy'):
            if not (voice / name).is_file():
                raise ValueError('训练模型文件缺失：' + name + '；不会使用基础权重代替')
        self.speaker = int(profile.get('speaker_id', vp.get('speaker_id', 3000)))
        provider = profile.get('acceleration', 'DML')
        if provider not in ('DML', 'CPU'):
            raise ValueError('此Windows运行包支持 DML/Vulkan 或显式CPU模式')
        offloads = []
        class OffloadLog(logging.Handler):
            def emit(self, record):
                match = re.search(r'offloaded (\d+)/(\d+) layers to GPU', record.getMessage())
                if match:
                    offloads.append(tuple(map(int, match.groups())))
        handler = OffloadLog()
        logger.addHandler(handler)
        try:
            self.engine = TTSEngine(model_dir=str(voice), base_dir=str(base), onnx_provider=provider,
                                    llm_use_gpu=provider != 'CPU', chunk_size=12, subprocess_decoder=False)
        finally:
            logger.removeHandler(handler)
        try:
            if not self.engine.ready:
                raise RuntimeError('本地模型加载失败，请查看 data/logs 与 vendor/log；未回退到其他模型')
            active = self.engine.decoder._dec.active_provider
            if provider == 'DML' and active != 'DmlExecutionProvider':
                raise RuntimeError('没有实际启用DirectML；请更新显卡驱动，或手动选择CPU模式')
            if provider == 'DML' and (len(offloads) != 2 or not all(n == total and n > 0 for n, total in offloads)):
                raise RuntimeError('未确认Talker和Predictor完整GPU卸载；已停止，未静默回退CPU')
            self.info = {'decoder': active, 'talker': 'Vulkan' if provider == 'DML' else 'CPU',
                         'speaker_id': self.speaker, 'model_name': vp['name'],
                         'gpu_layers': [f'{n}/{total}' for n, total in offloads]}
            self.stream = self.engine.create_stream(n_ctx=2048)
            self.config = TTSConfig

        except Exception:
            self.engine.shutdown()
            raise

    def render(self, text, language, path, instruct=''):
        import numpy as np
        cfg = self.config(streaming=True, seed=42, sub_seed=45, temperature=.8, sub_temperature=.8, max_steps=1500)
        result = self.stream.custom(text, speaker=self.speaker,
                                    language={'zh': 'chinese', 'ja': 'japanese', 'en': 'english'}[language],
                                    instruct=instruct, config=cfg)
        if result is None or result.audio is None or not len(result.audio) or not np.isfinite(result.audio).all():
            raise RuntimeError('本地模型未生成有效音频，未切换其他音色')
        if len(result.codes) >= cfg.max_steps:
            raise RuntimeError('该段触及生成长度上限，请降低分段字数后重建任务')
        result.save(str(path))
        return dict(self.info)

    def close(self):
        try:
            self.stream.join()
        finally:
            self.engine.shutdown()

class Adapters:
    def __init__(self):
        self.local = None
        self.local_key = None
        self.lock = threading.RLock()
        self.active_info = {'status': '尚未加载（首次生成时加载）'}

    def translate(self, text, language, profile):
        target = {'zh': '简体中文', 'ja': '日语', 'en': '英语'}[language]
        body = {'model': profile['model'], 'temperature': .2, 'messages': [
            {'role': 'system', 'content': f'你是文学翻译。将用户文本翻译为{target}，只输出译文，保留称呼、语气与全部信息。不要解释、续写或添加标题。'},
            {'role': 'user', 'content': text}]}
        data = json.loads(request_json(profile['url'], body, profile.get('api_key', ''), int(profile.get('timeout', 180))))
        try:
            if not isinstance(data, dict) or 'error' in data or not isinstance(data.get('choices'), list):
                raise ValueError('翻译接口返回错误')
            result = data['choices'][0]['message']['content']
        except (TypeError, IndexError, KeyError):
            raise ValueError('翻译响应格式错误') from None
        if not isinstance(result, str) or not result.strip():
            raise ValueError('翻译模型返回空内容')
        return result.strip()

    def synthesize(self, profile, text, language, path, instruct=''):
        started = time.monotonic()
        spoken = normalize_text(text, language)
        if decoration_only(spoken):
            with wave.open(str(path), 'wb') as w:
                w.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
                w.writeframes(bytes(9600))
            return {'tts_text': spoken, 'mode': '装饰符停顿', 'elapsed': 0}
        if profile['kind'] == 'demo':
            demo_wav(spoken, path)
            return {'tts_text': spoken, 'mode': 'demo-tone', 'elapsed': round(time.monotonic() - started, 3)}
        if profile['kind'] == 'bundle':
            with self.lock:
                key = json.dumps(profile, sort_keys=True)
                if key != self.local_key:
                    self.active_info = {'status': '尚未加载'}
                    if self.local:
                        self.local.close()
                        self.local, self.local_key = None, None
                    self.local = LocalRenderer(profile)
                    self.local_key = key
                info = self.local.render(spoken, language, path, instruct)
                self.active_info = info
        else:
            fields = {'text': spoken, 'language': language, 'voice': profile.get('voice', ''),
                      'model': profile.get('model', ''), 'instruct': instruct}
            if profile['kind'] == 'openai':
                body = dict(profile.get('extra', {}))
                body.update({'input': spoken, 'model': fields['model'], 'voice': fields['voice'], 'response_format': 'wav'})
                if instruct:
                    body['instructions'] = instruct
            elif profile['kind'] == 'http':
                body = fill_template(profile.get('template') or {'text': '{text}', 'language': '{language}'}, fields)
            else:
                raise ValueError('所选连接不是TTS模型')
            audio = request_json(profile['url'], body, profile.get('api_key', ''), int(profile.get('timeout', 180)))
            canonical_wav(audio, path)
            info = {'mode': profile['kind'], 'profile': profile['name']}
        # Local result.save may be float WAV; convert once to the common book format.
        try:
            with wave.open(str(path), 'rb') as w:
                compatible = (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 24000)
        except wave.Error:
            compatible = False
        if not compatible:
            canonical_wav(path.read_bytes(), path)
        return {'tts_text': spoken, 'elapsed': round(time.monotonic() - started, 3), **info}

    def close(self):
        with self.lock:
            if self.local:
                self.local.close()
                self.local, self.local_key = None, None
