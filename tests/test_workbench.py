"""Integration tests: real loopback HTTP, real WAV/ZIP, no model or upstream network."""
import concurrent.futures
import contextlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request
import wave
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from adapters import decoration_only, fill_template, normalize_text, request_json
from core import Jobs, Settings, split_book, wav_frames
from server import Handler, Server

BOOK = "第一章 归途\n车站外，雨刚停。\n第二章 约定\n明天再见。"


@contextlib.contextmanager
def running(data):
    """Use an isolated data directory even if a real service is running."""
    with Server(("127.0.0.1", 0), Handler) as srv:
        srv.settings = Settings(data)
        srv.jobs = Jobs(srv.settings)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            thread.join(timeout=3)
            srv.jobs.shutdown()


def call(srv, path, body=None, *, key=None, login=True, headers=None):
    h = dict(headers or {})
    if login:
        h["Authorization"] = "Bearer " + srv.settings.value["token"]
    if key:
        h["Idempotency-Key"] = key
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        h["Content-Type"] = "application/json"
    url = f"http://127.0.0.1:{srv.server_port}" + path
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        response = opener.open(urllib.request.Request(url, data, h), timeout=8)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read()
        return response.status, json.loads(raw) if "json" in response.headers["Content-Type"] else raw


def wait_for(srv, job_id, expected):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        code, job = call(srv, "/api/jobs/" + job_id)
        if code == 200 and job["status"] == expected:
            return job
        if code != 200 or job["status"] == "failed":
            raise AssertionError(job)
        time.sleep(0.01)
    raise AssertionError(f"Expected {expected}; last snapshot: {job}")


class WorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)

    def test_concurrent_submission_and_replay_after_restart(self):
        payload = {"kind": "book", "text": BOOK}
        with running(self.data) as srv:
            def submit(_):
                return call(srv, "/api/jobs", payload, key="same-request")
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as workers:
                replies = list(workers.map(submit, range(12)))
            self.assertEqual({code for code, _ in replies}, {202})
            self.assertEqual(len({body["id"] for _, body in replies}), 1)
            self.assertEqual(len(list((self.data / "jobs").iterdir())), 1)
            job_id = replies[0][1]["id"]
            job = wait_for(srv, job_id, "completed")
            self.assertNotIn("submission", job)
            self.assertNotIn("same-request", (self.data / "jobs" / job_id / "job.json").read_text("utf-8"))
            conflict, _ = call(srv, "/api/jobs", {"kind": "book", "text": "不同的书"}, key="same-request")
            self.assertEqual(conflict, 409)
        with running(self.data) as restarted:
            _, replay = call(restarted, "/api/jobs", {"text": BOOK, "kind": "book"}, key="same-request")
            self.assertEqual((replay["id"], replay["status"]), (job_id, "completed"))

    def test_pause_checkpoint_then_resume(self):
        with running(self.data) as srv:
            original = srv.jobs.adapter.synthesize
            entered, release = threading.Event(), threading.Event()

            def slow_first(*args):
                entered.set()
                self.assertTrue(release.wait(4))
                return original(*args)

            srv.jobs.adapter.synthesize = slow_first
            _, job = call(srv, "/api/jobs", {"kind": "book", "text": BOOK})
            job_id = job["id"]
            try:
                self.assertTrue(entered.wait(2))
                _, state = call(srv, f"/api/jobs/{job_id}/pause", {})
                self.assertEqual(state["status"], "pausing")
            finally:
                release.set()
            self.assertEqual(wait_for(srv, job_id, "paused")["done"], 1)
            first = self.data / "jobs" / job_id / "000000.wav"
            before = first.stat().st_mtime_ns
        with running(self.data) as restarted:
            _, state = call(restarted, f"/api/jobs/{job_id}/resume", {})
            self.assertEqual(state["status"], "queued")
            self.assertEqual(wait_for(restarted, job_id, "completed")["done"], 4)
            self.assertEqual(first.stat().st_mtime_ns, before)

    def test_download_and_range(self):
        with running(self.data) as srv:
            _, task = call(srv, "/api/jobs", {"kind": "book", "text": BOOK})
            job = wait_for(srv, task["id"], "completed")
            self.assertEqual(len(job["outputs"]), 2)
            files = "/files/" + job["id"] + "/"
            code, prefix = call(srv, files + urllib.parse.quote(job["outputs"][0]),
                                headers={"Range": "bytes=0-3"})
            self.assertEqual((code, prefix), (206, b"RIFF"))
            code, buf = call(srv, files + urllib.parse.quote("有声书.zip"))
            self.assertEqual(code, 200)
            with zipfile.ZipFile(io.BytesIO(buf)) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(archive.read("原文.txt").decode(), BOOK)
                for name in job["outputs"]:
                    with wave.open(io.BytesIO(archive.read(name))) as wav:
                        self.assertEqual((wav.getframerate(), wav.getsampwidth()), (24000, 2))
                        self.assertGreater(wav.getnframes(), 0)

    def test_auth_and_key_redaction(self):
        with running(self.data) as srv:
            self.assertEqual(call(srv, "/api/jobs", login=False)[0], 401)
            self.assertEqual(call(srv, "/api/settings", {}, login=False, headers={"Origin": "https://example.invalid"})[0], 403)
            profile = {"kind": "http", "url": "https://example.invalid/tts", "api_key": "test-only"}
            code, saved = call(srv, "/api/profiles", profile)
            self.assertEqual(code, 200)
            self.assertTrue(saved["has_key"])
            self.assertNotIn("api_key", saved)
            self.assertNotIn("test-only", json.dumps(call(srv, "/api/config")[1]))
            _, changed = call(srv, "/api/profiles", {**saved, "url": "https://new.example.invalid/tts"})
            self.assertFalse(changed["has_key"])

    def test_without_submission_key_requests_are_distinct(self):
        jobs = Jobs(Settings(self.data), start=False)
        first = jobs.create({"text": BOOK})
        second = jobs.create({"text": BOOK})
        self.assertNotEqual(first["id"], second["id"])

    def test_invalid_provider_key_is_not_echoed_or_saved(self):
        with running(self.data) as srv:
            url = f"http://127.0.0.1:{srv.server_port}/health"
            key = "invalid-fixture\n"
            code, reply = call(srv, "/api/profiles", {"kind": "http", "url": url, "api_key": key})
            self.assertEqual(code, 400)
            self.assertNotIn(key.strip(), json.dumps(reply))
            self.assertNotIn(key.strip(), srv.settings.path.read_text("utf-8"))
            # Existing settings from older versions also need a guard before HTTP.
            with self.assertRaises(ValueError) as error:
                request_json(url, {}, key)
            self.assertNotIn(key.strip(), str(error.exception))

    def test_empty_key_and_non_text_input_never_enqueue(self):
        jobs = Jobs(Settings(self.data), start=False)
        for text, key in ((BOOK, ""), (None, "valid"), (["text"], None)):
            with self.subTest(text=text, key=key), self.assertRaises(ValueError):
                jobs.create({"text": text}, key)
        self.assertEqual(jobs.list(), [])

    def test_repeat_cancel_cannot_resume_a_running_segment(self):
        with running(self.data) as srv:
            entered, release = threading.Event(), threading.Event()
            calls = []

            def blocked_provider(*args):
                calls.append(1)
                entered.set()
                release.wait(5)
                raise RuntimeError("provider stopped")

            srv.jobs.adapter.synthesize = blocked_provider
            _, job = call(srv, "/api/jobs", {"kind": "book", "text": BOOK})
            path = "/api/jobs/" + job["id"]
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(call(srv, path + "/pause", {})[1]["status"], "pausing")
                for _ in range(2):
                    code, state = call(srv, path + "/cancel", {})
                    self.assertEqual((code, state["status"]), (200, "cancelling"))
                self.assertEqual(call(srv, path + "/resume", {})[0], 400)
            finally:
                release.set()
            wait_for(srv, job["id"], "cancelled")
            self.assertEqual(len(calls), 1)
            self.assertEqual(call(srv, path + "/resume", {})[0], 200)
            failed = wait_for(srv, job["id"], "failed")
            self.assertEqual((len(calls), failed["done"], failed["error"]), (2, 0, "provider stopped"))

    def test_queued_resume_has_one_pending_entry(self):
        jobs = Jobs(Settings(self.data), start=False)
        job_id = jobs.create({"kind": "book", "text": BOOK})["id"]
        barrier = threading.Barrier(4, timeout=3)

        def resume(_):
            barrier.wait()
            try:
                return jobs.control(job_id, "resume")["status"]
            except ValueError:
                return "rejected"

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for action in ("pause", "cancel") * 5:
                jobs.control(job_id, action)
                states = list(pool.map(resume, range(4)))
                self.assertCountEqual(states, ["queued", "rejected", "rejected", "rejected"])
        self.assertEqual(jobs.queue.qsize(), 1)

    def test_resume_rejects_missing_or_broken_header_before_requeue(self):
        settings = Settings(self.data)
        initial = Jobs(settings, start=False)
        job_id = initial.create({"kind": "book", "text": BOOK})["id"]
        # Simulate a persisted checkpoint at process exit, without a renderer.
        job = initial.jobs[job_id]
        job.update(status="running", done=1)
        initial.persist(job)
        restarted = Jobs(settings, start=False)
        path = restarted.root / job_id / "000000.wav"
        for header in (None, b"", b"RIFF", b"invalid header"):
            if header is not None:
                path.write_bytes(header)
            with self.subTest(header=header), self.assertRaises(ValueError):
                restarted.control(job_id, "resume")
            self.assertEqual(restarted.list()[0]["status"], "paused")
            self.assertTrue(restarted.queue.empty())

    def test_rejects_empty_or_truncated_checkpoint(self):
        # Run the real WAV parser on an in-memory boundary fixture. At most four
        # zero bytes follow the header. No rendering, playback or audio files.
        for declared, actual, expected in ((0, 0, None), (2000, 0, None), (4, 2, None),
                                           (4, 3, None), (2, 2, 1), (4, 4, 2)):
            header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + declared, b"WAVE",
                                 b"fmt ", 16, 1, 1, 24000, 48000, 2, 16, b"data", declared)
            with self.subTest(declared=declared, actual=actual), \
                    patch("builtins.open", return_value=io.BytesIO(header + bytes(actual))):
                if expected is None:
                    with self.assertRaises(ValueError):
                        wav_frames("checkpoint.header")
                else:
                    self.assertEqual(wav_frames("checkpoint.header"), expected)

    def test_long_book_keeps_text(self):
        text = ("第一章 测试\n" + "“文字不能丢失。”" * 200 + "\n") * 300
        chunks = split_book(text, 180)
        self.assertEqual("".join(c["text"] for c in chunks), "".join(text.splitlines()))
        self.assertEqual(len(text), 542400)
        self.assertEqual(len(chunks), 3300)
        self.assertLessEqual(max(len(c["text"]) for c in chunks), 180)

    def test_symbols_templates_and_pronunciation(self):
        self.assertEqual(normalize_text("“今天。”", "zh"), "今天。")
        self.assertEqual(normalize_text("今天。”", "zh"), "今天。")
        self.assertEqual(normalize_text("6'2\"", "zh"), "6'2\"")
        self.assertEqual(normalize_text("兄さん", "ja"), "にいさん")
        self.assertTrue(decoration_only("……（）"))
        self.assertEqual(fill_template("{text}", {"text": "{voice}", "voice": "unexpected"}), "{voice}")


if __name__ == "__main__":
    unittest.main()
