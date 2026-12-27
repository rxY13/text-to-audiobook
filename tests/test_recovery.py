import errno
import http.client
import json
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import soundfile as sf
from test_workbench import ROOT, BOOK, running, call, wait_for, split_book, Settings, wav_frames
from adapters import Adapters
from server import Server, Handler


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)

    def test_worker_survives_failed_checkpoint_and_health_reports_exit(self):
        with running(self.data) as srv:
            jobs = srv.jobs
            persist = jobs.persist

            def broken(job):
                if job['status'] == 'running':
                    raise OSError(errno.ENOSPC, 'disk full')
                if job['status'] == 'failed':
                    raise PermissionError('locked')
                persist(job)

            with patch.object(jobs, 'persist', broken), self.assertLogs(level='ERROR'):
                job = jobs.create({'text': 'first'})
                wait_for(srv, job['id'], 'failed')
            self.assertTrue(jobs.thread.is_alive())
            wait_for(srv, jobs.create({'text': 'second'})['id'], 'completed')
            jobs.shutdown()
            self.assertEqual(jobs.queue.unfinished_tasks, 0)
            self.assertEqual(call(srv, '/health')[0], 503)

    def test_local_float_and_short_stereo(self):
        adapter = Adapters()
        path = self.data / 'audio.wav'
        with patch('adapters.LocalRenderer') as renderer:
            for samples, rate in [([2., -2.], 24000), ([[.5, .5]], 48000)]:
                def render(text, language, output, instruct):
                    sf.write(output, samples, rate, subtype='FLOAT')
                    return {'decoder': 'test'}
                renderer.return_value.render.side_effect = render
                adapter.synthesize({'kind': 'bundle'}, 'word', 'en', path)
                self.assertEqual(wav_frames(path), len(samples))
            renderer.side_effect = RuntimeError('broken')
            with self.assertRaises(RuntimeError):
                adapter.synthesize({'kind': 'bundle', 'id': 'new'}, 'word', 'en', path)
            self.assertNotIn('decoder', adapter.active_info)

    def test_translation_boundaries(self):
        text = '\u3000# 第一章\n　\n---\n第一部电影是在去年拍的。\n第2話\n***'
        self.assertEqual([c['chapter'] for c in split_book(text)], [1, 1, 1, 2, 2])
        self.assertEqual(split_book('a' * 20 + '. ' + 'b' * 25, 40)[0]['text'], 'a' * 20 + '. ')
        with running(self.data) as srv:
            p = srv.settings.save_profile(dict(kind='translation', model='m', url='https://example.org'))
            with patch.object(srv.jobs.adapter, 'translate', return_value='word') as translate:
                j = srv.jobs.create(dict(text=text, translate=True, translator_id=p['id']))
                wait_for(srv, j['id'], 'completed')
                self.assertEqual([a.args[0] for a in translate.call_args_list],
                                 ['# 第一章', '第一部电影是在去年拍的。', '第2話'])
            for data in [{'error': 'bad'}, {'choices': []}, {'choices': [{'message': {'content': None}}]}]:
                with patch('adapters.request_json', return_value=json.dumps(data)), self.assertRaises(ValueError):
                    srv.jobs.adapter.translate('a', 'en', p)
            with self.assertRaises(ValueError):
                srv.settings.save_profile(dict(kind='http', url='https://user:pass@example.org'))

    def test_merge_recovery_and_reload(self):
        with running(self.data) as srv:
            with patch.object(zipfile.ZipFile, 'write', side_effect=OSError('full')):
                id = srv.jobs.create(dict(text=BOOK))['id']
                deadline = time.monotonic() + 5
                while srv.jobs.snapshot(id)['status'] != 'failed' and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(srv.jobs.snapshot(id)['status'], 'failed')
                folder = srv.jobs.root / id
                self.assertFalse((folder / '有声书.zip').exists())
            srv.jobs.control(id, 'resume')
            j = wait_for(srv, id, 'completed')
            self.assertEqual(j['seconds'], sum(wav_frames(folder / n) for n in j['outputs']) / 24000)
            with zipfile.ZipFile(folder / '有声书.zip') as z:
                self.assertIsNone(z.testzip())
            (folder / 'chunks.json').unlink()
        with running(self.data) as srv:
            self.assertNotIn('chunks', srv.jobs.jobs[id])
            self.assertEqual(call(srv, '/audio?id=' + id)[0], 200)

    def test_http_contract(self):
        with running(self.data) as srv:
            token = srv.settings.get('token')
            cookie = {'Cookie': 'suisen_session=' + token}
            for path in ['/prepare', '/tts', '/v1/audio/speech']:
                self.assertEqual(call(srv, path + '?text=test', login=False, headers=cookie)[0], 403)
            origin = {'Origin': 'https://example.org'}
            self.assertEqual(call(srv, '/api/jobs', {}, login=False, headers={**cookie, **origin})[0], 403)
            code, job = call(srv, '/api/jobs', dict(text=BOOK, gap_ms=None, chunk_chars=None), headers=origin)
            self.assertEqual(code, 202)
            id = job['id']
            wait_for(srv, id, 'completed')
            path = '/api/jobs/' + id
            self.assertEqual(call(srv, path + '/extra/junk')[0], 404)
            def request(method, path, **headers):
                c = http.client.HTTPConnection(*srv.server_address, timeout=4)
                self.addCleanup(c.close)
                c.request(method, path, headers={'Authorization': 'Bearer ' + token, **headers})
                response = c.getresponse()
                response.read()
                return response
            for rg in ['bytes=-', 'bytes=99999999-', 'bytes=3-1', 'bytes=-0']:
                reply = request('GET', '/audio?id=' + id, Range=rg)
                self.assertEqual(reply.status, 416)
                self.assertRegex(reply.getheader('Content-Range'), r'^bytes \*/\d+$')
            self.assertEqual(request('POST', '/api/jobs', **{'Transfer-Encoding': 'chunked'}).status, 411)
            self.assertEqual(request('DELETE', path).status, 200)
            self.assertEqual(call(srv, path)[0], 404)
            with patch('server.WAIT_SECONDS', 0), patch.object(srv.jobs, 'snapshot',
                    return_value=dict(status='merging', error='')):
                self.assertEqual(call(srv, '/tts', dict(text='word'))[0], 504)

    def test_exclusive_process_and_restart(self):
        settings = Settings(self.data)
        with Server(('127.0.0.1', 0), Handler) as spare:
            port = spare.server_port
        cmd = [sys.executable, str(ROOT / 'app/server.py'), '--data-dir', str(self.data)]
        process = subprocess.Popen(cmd + ['--port', str(port)], stdout=subprocess.DEVNULL)
        def online():
            for _ in range(100):
                self.assertIsNone(process.poll())
                try:
                    if call(endpoint, '/health')[0] == 200:
                        return
                except OSError:
                    pass
                time.sleep(.05)
            self.fail('service did not recover')
        from types import SimpleNamespace
        endpoint = SimpleNamespace(settings=settings, server_port=port)
        try:
            online()
            for args in [['--port', '0'], ['--data-dir', str(self.data / 'other'), '--port', str(port)]]:
                result = subprocess.run(cmd + args, capture_output=True, timeout=6)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'RuntimeError' if len(args) == 2 else b'OSError', result.stderr)
            with Server(('127.0.0.1', 0), Handler) as occupied:
                net = dict(host='127.0.0.1', port=occupied.server_port)
                self.assertEqual(call(endpoint, '/api/settings', dict(network=net))[0], 200)
                self.assertEqual(call(endpoint, '/api/restart', {})[0], 200)
                for _ in range(100):
                    if Settings(self.data).get('network')['port'] == port:
                        break
                    time.sleep(.05)
                self.assertEqual(Settings(self.data).get('network')['port'], port)
                online()
            call(endpoint, '/api/shutdown', {})
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
