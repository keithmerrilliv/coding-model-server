"""scraping/refresh_apple_docs.sh publishes only a harvest it can trust.

The script runs for real here, copied into a throwaway repo whose crawler,
ingester and curl are stubs: nothing reaches Apple or the RAG. The stubs log
what would have been deleted and ingested, so each test reads the decision
straight off the run.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRAPING = Path(__file__).resolve().parent.parent / "scraping"

FAKE_CRAWL = r'''
import json, os, sys
out = sys.argv[sys.argv.index("--out") + 1]
for fw, n in json.loads(os.environ["FAKE_HARVEST"]).items():
    with open(os.path.join(out, fw + ".jsonl"), "w") as f:
        f.writelines("{}\n" for _ in range(n))
sys.exit(int(os.environ.get("FAKE_CRAWL_RC", "0")))
'''
FAKE_INGEST = r'''
import os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write("ingest " + os.path.basename(sys.argv[-1]) + "\n")
'''
FAKE_CURL = r'''#!/bin/bash
echo "delete $*" >> "$FAKE_LOG"
printf 200
'''


@pytest.fixture
def refresh(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scraping").mkdir(parents=True)
    for name in ("refresh_apple_docs.sh", "apple_docs_gate.py"):
        if (SCRAPING / name).exists():
            shutil.copy(SCRAPING / name, repo / "scraping" / name)
    (repo / "scraping" / "scrape_apple_docs_json.py").write_text(FAKE_CRAWL)
    (repo / "scraping" / "ingest_apple_docs_json.py").write_text(FAKE_INGEST)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(FAKE_CURL)
    (bin_dir / "curl").chmod(0o755)
    # A space in the state path is what broke the old `xargs rm -rf` cleanup.
    state = tmp_path / "apple docs state"
    state.mkdir()
    stamp = state / "last_success.json"
    log = tmp_path / "actions.log"

    def run(harvest, *frameworks, crawl_rc=0, baseline=None):
        if baseline is not None:
            stamp.write_text(json.dumps({"counts": baseline}))
        env = {**os.environ,
               "PATH": f"{bin_dir}:{os.environ['PATH']}",
               "ADMIN_API_KEY": "test-key",
               "APPLE_DOCS_STATE_DIR": str(state),
               "FAKE_HARVEST": json.dumps(harvest),
               "FAKE_CRAWL_RC": str(crawl_rc),
               "FAKE_LOG": str(log)}
        # cwd inside tmp: a cleanup that splits the state path on its space
        # removes relative paths such as ./docs from wherever it runs.
        sandbox = tmp_path / "cwd"
        sandbox.mkdir(exist_ok=True)
        rc = subprocess.run(["bash", str(repo / "scraping" / "refresh_apple_docs.sh"),
                             *frameworks], env=env, cwd=sandbox, timeout=120).returncode
        ingested = sorted(line.split()[1] for line in
                          (log.read_text().splitlines() if log.exists() else [])
                          if line.startswith("ingest "))
        counts = json.loads(stamp.read_text())["counts"] if stamp.exists() else None
        return rc, ingested, counts

    run.state = state
    return run


def test_a_failed_crawl_publishes_nothing(refresh):
    rc, ingested, counts = refresh({"Metal": 100}, crawl_rc=1,
                                   baseline={"Metal": 100})
    assert rc != 0
    assert ingested == []
    assert counts == {"Metal": 100}


def test_an_empty_harvest_is_refused_and_keeps_the_baseline(refresh):
    rc, ingested, counts = refresh({}, baseline={"Metal": 100, "SwiftUI": 200})
    assert rc != 0
    assert ingested == []
    assert counts == {"Metal": 100, "SwiftUI": 200}


def test_a_collapsed_framework_does_not_become_the_baseline(refresh):
    rc, ingested, counts = refresh({"Metal": 10, "SwiftUI": 220},
                                   baseline={"Metal": 100, "SwiftUI": 200})
    assert rc == 0
    assert ingested == ["SwiftUI.jsonl"]
    assert counts == {"Metal": 100, "SwiftUI": 220}


def test_a_filtered_run_merges_into_the_stamp(refresh):
    rc, ingested, counts = refresh({"Metal": 110}, "Metal",
                                   baseline={"Metal": 100, "SwiftUI": 200})
    assert rc == 0
    assert ingested == ["Metal.jsonl"]
    assert counts == {"Metal": 110, "SwiftUI": 200}


def test_old_run_dirs_are_pruned_under_a_path_with_spaces(refresh):
    for i in range(1, 6):
        (refresh.state / f"run-20000101-00000{i}").mkdir()
    rc, _, _ = refresh({"Metal": 100})
    assert rc == 0
    runs = sorted(p.name for p in refresh.state.glob("run-*"))
    assert len(runs) == 3
    assert runs[:2] == ["run-20000101-000004", "run-20000101-000005"]
