"""Check the local cron entry without using a real crontab or publisher."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix" or shutil.which("bash") is None, reason="POSIX shell is unavailable")
def test_local_cron_plan_carries_workspace_in_a_clean_environment(tmp_path: Path) -> None:
    producer = tmp_path / "news checkout"
    producer.mkdir()
    setup = producer / "setup_cron.sh"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "setup_cron.sh", setup)
    lake = tmp_path / "lake checkout"
    runner = lake / "infra/scripts/data_lake/run_news_capture.py"
    runner.parent.mkdir(parents=True)
    runner.touch()
    wrapper = lake / "infra/scripts/setup/run-python3.sh"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('#!/bin/sh\n[ "$1" != "-c" ] || exit 0\nprintf "%s\\n" "$SOLO_BOOK_DEV_ROOT"\n')
    wrapper.chmod(0o700)
    book_dev = tmp_path / "Book Dev"
    (book_dev / "github/bookchaowalit").mkdir(parents=True)
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    plan = subprocess.run(
        ["bash", setup, "plan"],
        env={
            **env,
            "SOLO_DATA_LAKE_ROOT": str(lake),
            "SOLO_EMPIRE_DATA_LAKE_URI": str(tmp_path),
            "SOLO_BOOK_DEV_ROOT": str(book_dev),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    assert not (producer / "data").exists()
    entry = next(line for line in plan.stdout.splitlines() if line.startswith("15 */2 "))
    log = producer / "data/logs/cron.log"
    log.parent.mkdir(parents=True)
    subprocess.run(["/bin/sh", "-c", entry.split(maxsplit=5)[5]], env=env, check=True)
    assert log.read_text().strip() == str(book_dev)

    table = tmp_path / "crontab"
    original = "30 7 * * * /bin/true\n15 */2 * * * /bin/false # book-news-scraping-feeds\n"
    table.write_text(original)
    commands = tmp_path / "bin"
    commands.mkdir()
    cron = commands / "crontab"
    cron.write_text(
        "#!/bin/sh\nset -e\n"
        'case "$1" in\n'
        '  -l) cat "$CRON_TABLE";;\n'
        '  -) cat > "$CRON_TABLE.new"; [ "$REJECT_CRON_UPDATE" != yes ] || exit 6; '
        'mv "$CRON_TABLE.new" "$CRON_TABLE";;\n'
        "  *) exit 7;;\n"
        "esac\n"
    )
    cron.chmod(0o700)
    install_env = {
        "PATH": f"{commands}{os.pathsep}{env['PATH']}",
        "CRON_TABLE": str(table),
        "SOLO_DATA_LAKE_ROOT": str(lake),
        "SOLO_EMPIRE_DATA_LAKE_URI": str(tmp_path),
    }
    install = ["bash", str(setup), "install"]
    missing = subprocess.run(install, env=install_env, capture_output=True, text=True)
    assert missing.returncode == 1 and "SOLO_BOOK_DEV_ROOT" in missing.stderr
    assert table.read_text() == original
    install_env["SOLO_BOOK_DEV_ROOT"] = str(book_dev)
    rejected = subprocess.run(install, env={**install_env, "REJECT_CRON_UPDATE": "yes"}, capture_output=True)
    assert rejected.returncode == 6
    assert table.read_text() == original
    subprocess.run(install, env=install_env, capture_output=True, check=True)
    assert table.read_text().splitlines() == [original.splitlines()[0], entry]
