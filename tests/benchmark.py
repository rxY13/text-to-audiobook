"""Offline loopback benchmark using the built-in demo renderer."""
import http.client
import os
import subprocess
import sys
from test_workbench import running, call, wait_for, split_book
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter, sleep
from math import ceil
from pathlib import Path
import tempfile


def wave(n, fn):
    gate = Barrier(n, timeout=15)

    def invoke(index):
        gate.wait()
        start = perf_counter()
        value = fn(index)
        return start, perf_counter(), value

    with ThreadPoolExecutor(n) as pool:
        rows = list(pool.map(invoke, range(n)))
    return rows


def report(label, rows, seconds):
    ms = sorted((end-start)*1000 for start, end, _ in rows)
    print(label, len(ms), 'seconds', round(seconds, 4), 'req/s', round(len(ms)/seconds, 2),
          'P50/P95/P99 ms', *(round(ms[ceil(len(ms)*p/100)-1], 3) for p in (50, 95, 99)))


def duration(rows):
    return max(r[1] for r in rows) - min(r[0] for r in rows)


def crash(data):
    with running(data) as srv:
        renderer = srv.jobs.adapter.synthesize
        count = 0

        def interrupted(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 4:
                os._exit(73)  # Child only. No shutdown or queue cleanup.
            return renderer(*args, **kwargs)

        srv.jobs.adapter.synthesize = interrupted
        srv.jobs.create({'text': '春天到了，去公园散步。Hello world!\n'*12})
        sleep(10)
        raise RuntimeError('crash point missed')


def main():
    book = ''.join(f'第{k}章 旅行\n' + '小雨停了，天边出现彩虹。Hello, world! Shall we go? '*60+'\n'
                   for k in range(1,101))
    rows = []
    for _ in range(10):
        start = perf_counter()
        parts = split_book(book)
        rows.append((start, perf_counter(), None))
        assert ''.join(p['text'] for p in parts) == ''.join(s.strip() for s in book.splitlines())
        assert max(len(p['text']) for p in parts) <= 180
        assert len(set(p['chapter'] for p in parts)) == 100
    elapsed = sum(b-a for a,b,_ in rows)
    report('split', rows, elapsed)
    print('chars', len(book), 'chunks', len(parts), 'chars/s', round(len(book)*10/elapsed))

    with tempfile.TemporaryDirectory() as tmp, running(Path(tmp)) as srv:
        rows = wave(16, lambda _: call(srv, '/api/jobs', {'text':'你好，世界。Hello world!'}, key='same'))
        assert all(x[2][0] == 202 for x in rows)
        jid, = {r[2][1]['id'] for r in rows}
        assert len(srv.jobs.list()) == 1
        report('same key', rows, duration(rows))
        wait_for(srv, jid, 'completed')
        url = '/audio?id='+jid
        code, full = call(srv, url)
        assert code == 200 and len(full) > 4096
        rows = []
        for k in range(100):
            pos = k*997 % (len(full)-4096)
            start = perf_counter()
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=8)
            try:
                conn.request('GET', url, headers={
                    'Authorization': 'Bearer '+srv.settings.get('token'),
                    'Range': f'bytes={pos}-{pos+4095}'})
                response = conn.getresponse()
                data = response.read()
                code = response.status
            finally:
                conn.close()
            rows.append((start, perf_counter(), None))
            assert response.getheader('Content-Range') == f'bytes {pos}-{pos+4095}/{len(full)}'
            assert code == 206 and data == full[pos:pos+4096]
        report('range', rows, duration(rows))

    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run([sys.executable, __file__, 'child', tmp], timeout=25)
        assert result.returncode == 73
        start = perf_counter()
        with running(Path(tmp)) as srv:
            job, = srv.jobs.list()
            assert job['status'] == 'paused' and job['done'] == 3
            ready = perf_counter()
            srv.jobs.control(job['id'], 'resume')
            final = wait_for(srv, job['id'], 'completed')
            assert final['total'] == final['done'] == 12
            print('paused ms', round((ready-start)*1000,3),
                  'restart through completion ms', round((perf_counter()-start)*1000,3))


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('Assertions required')
    if sys.argv[1:2] == ['child']:
        crash(Path(sys.argv[2]))
    else:
        main()
