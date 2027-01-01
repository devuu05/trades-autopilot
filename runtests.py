"""Run every test file at the same time: python runtests.py"""

import subprocess
import sys
from pathlib import Path

files = sorted(Path(__file__).parent.glob("tests/test_*.py"))
runs = [(f, subprocess.Popen([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(f)],
                             cwd=Path(__file__).parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
        for f in files]
failed = False
for f, run in runs:
    output = run.communicate()[0]
    failed |= run.returncode != 0
    print(f"{f.name}: {output.strip().splitlines()[-1]}" if run.returncode == 0 else output)
sys.exit(failed)
