"""The container start script repairs ownership as root in folders the app user
can write to, so it must not follow a symlink out of them."""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")


def test_every_recursive_repair_leaves_symlink_targets_alone():
    repairs = re.findall(r"xargs .*chown.*", SCRIPT)
    assert repairs and all("chown -h " in line for line in repairs)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() != 0, reason="changing ownership needs root")
def test_repair_changes_files_but_not_a_symlink_target(tmp_path):
    outside = tmp_path / "outside"
    outside.touch()
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").touch()
    (data / "link").symlink_to(outside)
    loop = re.search(r"^for dir in /app .*?^done$", SCRIPT, re.S | re.M).group(0)
    loop = loop.replace("/app /app/data /app/logs", f"'{data}'")
    subprocess.run(["sh", "-c", loop], check=True, env={**os.environ, "PUID": "4321", "PGID": "4321"})
    assert (data / "file").stat().st_uid == 4321
    assert (data / "link").lstat().st_uid == 4321
    assert outside.stat().st_uid == 0


def test_env_files_stay_out_of_the_image():
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert {".env", ".env.*", "!.env.example"} <= set(lines)
