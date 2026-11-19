"""Retry transport failures only; digest mismatches are always fatal."""
from pathlib import Path
import sys
import time
import urllib.error
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native_runtime import prepare

for attempt in range(3):
    try:
        prepare()
        break
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        if attempt == 2:
            raise
        time.sleep(2)
