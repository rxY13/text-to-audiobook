"""Launch a real Python server and exercise the Java CLI from a clean temporary directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from test_workbench import ROOT, running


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
                result = subprocess.run([*java, *args], capture_output=True, env=env,
                                        timeout=30, cwd=work)
                if result.returncode:
                    raise AssertionError(result.stderr.decode("utf-8", errors="replace"))
                assert env["SUISEN_TOKEN"].encode() not in result.stdout + result.stderr
                if args[0] == "submit":
                    return result.stdout.decode("ascii").strip()

            story = ROOT / "examples/story.txt"
            args = ["submit", str(story), "zh", "book-import-42"]
            first = cli(*args)
            assert len(first) == 32 and cli(*args) == first
            assert len(srv.jobs.list()) == 1
            cli("export", first, "story.zip")
            with zipfile.ZipFile(work / "story.zip") as archive:
                assert archive.testzip() is None
                names = [n for n in archive.namelist() if n.endswith(".wav")]
                assert len(names) == 2 and all(archive.read(n)[:4] == b"RIFF" for n in names)
                assert archive.read("原文.txt").decode() == story.read_text(encoding="utf-8").strip()
            print(json.dumps({"submissions": 2, "jobs": 1, "chapters": len(names),
                              "zip_crc": "ok", "engine": "demo-tone"}))


if __name__ == "__main__":
    main()
