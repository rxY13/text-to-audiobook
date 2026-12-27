"""Launch a real Python server and exercise the Java CLI from a clean temporary directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch
import zipfile

from test_workbench import ROOT, running, wait_for
import adapters


def main():
    if len(sys.argv) > 1:
        java = sys.argv[1:]
    else:
        java = ["java", "-jar", str(ROOT / "java-client/target/suisen.jar")]
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        with running(work / "state") as srv:
            env = dict(os.environ, SUISEN_URL=f"http://127.0.0.1:{srv.server_port}",
                       SUISEN_TOKEN=srv.settings.value["token"], SUISEN_PROFILE="demo-tone")

            def cli(*args):
                # Java's console encoding can differ from the file encoding on Windows.
                # Only submit's machine-readable ASCII ID is part of our stdout contract.
                # Older Windows Java launchers can replace Unicode argv with '?'.
                # The Windows environment block preserves the original UTF-16 path.
                child_env = env.copy()
                if os.name == "nt" and args[0] in ("submit", "export"):
                    args = list(args)
                    index = 1 if args[0] == "submit" else 2
                    child_env["SUISEN_PATH"], args[index] = args[index], "--env-path"
                result = subprocess.run([*java, *args], capture_output=True, env=child_env,
                                        timeout=30, cwd=work)
                if result.returncode:
                    raise AssertionError(result.stderr.decode("utf-8", errors="replace"))
                assert env["SUISEN_TOKEN"].encode() not in result.stdout + result.stderr
                if args[0] == "submit":
                    return result.stdout.decode("ascii").strip()
                return result.stderr.decode("ascii", errors="replace")

            story = work / "中文 故事.txt"
            story.write_text((ROOT / "examples/story.txt").read_text("utf-8-sig"), "utf-8-sig")
            args = ["submit", str(story), "zh", "book-import-42"]
            started, release = threading.Event(), threading.Event()
            render = adapters.demo_wav

            def gated(text, path):
                started.set()
                if not release.wait(25):
                    raise TimeoutError("pause was not issued")
                render(text, path)

            with patch.object(adapters, "demo_wav", gated):
                try:
                    first = cli(*args)
                    assert started.wait(5)
                    assert srv.jobs.snapshot(first)["title"] == story.name
                    assert len(first) == 32 and cli(*args) == first
                    assert len(srv.jobs.list()) == 1
                    assert "pausing" in cli("pause", first)
                finally:
                    release.set()
                wait_for(srv, first, "paused")
            assert "paused" in cli("status", first)
            assert "queued" in cli("resume", first)
            cli("export", first, "导出 结果/story.zip")
            with zipfile.ZipFile(work / "导出 结果/story.zip") as archive:
                assert archive.testzip() is None
                names = [n for n in archive.namelist() if n.endswith(".wav")]
                assert len(names) == 2 and all(archive.read(n)[:4] == b"RIFF" for n in names)
                assert archive.read("原文.txt").decode() == story.read_bytes().decode("utf-8-sig").strip()
            print(json.dumps({"submissions": 2, "jobs": 1, "chapters": len(names),
                              "zip_crc": "ok", "engine": "demo-tone"}))


if __name__ == "__main__":
    main()
