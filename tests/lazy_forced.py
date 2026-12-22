"""A pytest plugin that makes EVERY transcript the reader holds lazy (kernel/record_store.py): the switch on, no size floor and
no decoded tail, so a suite written for lists runs against records that are read from the file each time.

    python3 -m pytest -p tests.lazy_forced tests/test_event_model_golden.py …

Not a test, and not loaded by a plain run. ROMP_RECORD_STORE in the environment picks the scanner (default `lazy`)."""
import importlib.util
import os
import sys
from pathlib import Path

os.environ.setdefault("ROMP_RECORD_STORE", "lazy")
_spec = importlib.util.spec_from_file_location("romp_record_store", Path(__file__).resolve().parent.parent / "kernel" / "record_store.py")
_rs = importlib.util.module_from_spec(_spec)
sys.modules["romp_record_store"] = _rs
_spec.loader.exec_module(_rs)
_rs.MIN_BYTES = _rs.TAIL_KEEP = _rs.TAIL_MAX = 0
_rs.BOOK_READS = False                 # the plugin asks one question, whether the ANSWERS are the same; what a lazy entry weighs
_rs.frozen_bytes = lambda ent: 0       # and which reads are booked are tests/test_record_store.py's


def pytest_terminal_summary(terminalreporter):
    c = _rs.counters()
    terminalreporter.write_line("lazy records: %d native and %d python scans, %d freezes, %d single and %d walked decodes, %d stale"
                                % (c["nativeScans"], c["pythonScans"], c["freezes"], c["singles"], c["walked"], c["stale"]))
