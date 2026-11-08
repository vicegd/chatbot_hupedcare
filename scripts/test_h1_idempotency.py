#!/usr/bin/env python3
"""
H1 idempotent ingestion test, run against the real collector.

Executes src/collector.py:run_collector() three times in a temporary data folder.
Only the external boundaries are replaced: FTP download, SQL extraction and the
embedding call. Cache reconciliation, text extraction, corpus assembly, source
labels and the hash gate are the production code.

  Pass 1, fresh run:     every file is extracted and the index is built.
  Pass 2, no changes:    nothing is extracted and reindexing is skipped.
  Pass 3, partial update: K files modified and D deleted. Only the K files are
                         extracted, D cache entries are purged, and the index
                         is rebuilt.

Fixtures are neutral placeholder text. Nothing under data/ is read or modified.

Usage:
    python scripts/test_h1_idempotency.py
    python scripts/test_h1_idempotency.py --files 20 --modify 5
"""

import argparse
import os
import re
import shutil
import sys
import tempfile
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "src"))
os.environ["COLLECTOR_MIN_INTERVAL_SECONDS"] = "0"

DEFAULT_FILES = 12
SUBFOLDER = "training_material"


def fixture_name(index, total):
    """Name a fixture. The last two use HTML and sit in a subfolder with an underscore."""
    if index >= total - 2:
        return f"{SUBFOLDER}/module_{index:02d}_page.html"
    return f"document_{index:02d}_notes.txt"


def fixture_text(index, name):
    lines = [f"Fixture {index} line {line}: neutral placeholder text for ingestion testing." for line in range(4)]
    if name.endswith(".html"):
        return "<html><body>\n" + "\n".join(f"<p>{line}</p>" for line in lines) + "\n</body></html>\n"
    return "\n".join(lines) + "\n"


def write_fixture(root, name, text):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def parse_args():
    parser = argparse.ArgumentParser(description="H1 idempotency test against the real collector")
    parser.add_argument("--files", type=int, default=DEFAULT_FILES)
    parser.add_argument("--modify", type=int, default=3)
    parser.add_argument("--delete", type=int, default=1)
    return parser.parse_args()


def main():
    args = parse_args()
    n_files = max(args.files, 4)
    n_modify = min(args.modify, n_files - 3)
    n_delete = min(args.delete, n_files - n_modify - 2)

    import utils.helper as helper

    tmpdir = tempfile.mkdtemp(prefix="hupedcare_h1_")
    helper.config["storage"]["data_folder"] = tmpdir
    helper.metadata = {}

    import collector
    import utils.ftp_collector as ftp_collector
    import utils.sql_collector as sql_collector
    import utils.vector_processor as vector_processor

    events = []

    class RecordingBus(collector.EventBus):
        def publish(self, name, *args, **kwargs):
            events.append((name, kwargs))
            return super().publish(name, *args, **kwargs)

    collector.EventBus = RecordingBus
    ftp_collector.sync_ftp_files = lambda metadata, temp_folder: ([], metadata)
    sql_collector.collect_sql_data = lambda config: "[DB | STRUCTURE (fixture): placeholder]\nrecord\n"
    vector_processor.update_vector_db = lambda: None

    def run_pass():
        events.clear()
        helper.metadata = helper.load_metadata()
        collector.run_collector()
        names = [name for name, _ in events]
        return {
            "extracted": sorted(kw["file"] for name, kw in events if name == "file_extracted"),
            "purged": sorted(kw["cache_file"] for name, kw in events if name == "orphan_cache_purged"),
            "failed": names.count("file_extraction_failed"),
            "reindexed": "vector_update_completed" in names,
            "reindex_skipped": "vector_update_skipped" in names,
        }

    try:
        downloads = os.path.join(tmpdir, "TEMP_DOWNLOADS")
        names = [fixture_name(i, n_files) for i in range(n_files)]
        for index, name in enumerate(names):
            write_fixture(downloads, name, fixture_text(index, name))

        first = run_pass()
        with open(os.path.join(tmpdir, "master_context.txt"), encoding="utf-8") as handle:
            labels = sorted(re.findall(r"^--- SOURCE: (.+?) ---$", handle.read(), re.M))
        second = run_pass()

        time.sleep(0.05)  # keeps the appended files' mtime ahead of their cache entries
        modified = names[:n_modify]
        deleted = names[n_modify:n_modify + n_delete]
        for index, name in enumerate(modified):
            with open(os.path.join(downloads, name), "a", encoding="utf-8") as handle:
                handle.write(f"Appended revision for fixture {index}.\n")
        for name in deleted:
            os.remove(os.path.join(downloads, name))
        third = run_pass()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    remaining = n_files - n_delete
    checks = [
        ("Pass 1 extracts every file", len(first["extracted"]) == n_files and first["failed"] == 0),
        ("Pass 1 builds the index", first["reindexed"]),
        ("Source labels equal original relative paths", labels == sorted(names)),
        ("Pass 2 extracts nothing", second["extracted"] == []),
        ("Pass 2 skips reindexing", second["reindex_skipped"] and not second["reindexed"]),
        ("Pass 3 extracts exactly the modified files", third["extracted"] == sorted(modified)),
        ("Pass 3 purges the deleted files", len(third["purged"]) == n_delete),
        ("Pass 3 rebuilds the index", third["reindexed"]),
    ]

    print(f"\nH1: {n_files} files, {n_modify} modified, {n_delete} deleted")
    print(f"Pass 1: extracted {len(first['extracted'])}/{n_files}")
    print(f"Pass 2: extracted {len(second['extracted'])}/{n_files}, skip rate 100.0%"
          if not second["extracted"] else f"Pass 2: extracted {len(second['extracted'])}/{n_files}")
    print(f"Pass 3: extracted {len(third['extracted'])}/{remaining}, "
          f"skip rate {(1 - len(third['extracted']) / remaining) * 100:.1f}%, "
          f"purged {len(third['purged'])}")
    for label, passed in checks:
        print(f"  {'OK  ' if passed else 'FAIL'} {label}")
    passed = all(result for _, result in checks)
    print(f"H1: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
