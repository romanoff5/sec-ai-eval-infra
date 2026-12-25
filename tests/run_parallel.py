"""Run every tests/test_*.py in its own process, several at a time. Same tests as 'unittest discover'.

The files share no state, and most of their time is spent waiting for bash and PowerShell. A file that
fails, or in which no test ran, fails the run.
"""
import concurrent.futures
import pathlib
import re
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]


def run_file(path):
    done = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(path.parent), "-p", path.name, "-v"],
                          cwd=path.parents[1], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace")
    ran = re.search(r"^Ran (\d+) tests? in", done.stderr, re.M)
    skipped = re.search(r"^OK \(skipped=(\d+)\)", done.stderr, re.M)
    return path.name, done.returncode, int(ran[1]) if ran else 0, int(skipped[1]) if skipped else 0, done.stderr


def main(folder=ROOT / "tests", workers=4):
    files, start = sorted(pathlib.Path(folder).glob("test_*.py")), time.monotonic()
    total = all_skipped = 0
    failed = []
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for name, code, ran, skipped, output in pool.map(run_file, files):
            # Only the lines of the whole run start with "Ran" or "OK", as ci-local.ps1 reads them.
            print("\n".join(f"  {line}" for line in output.splitlines()), file=sys.stderr)
            total, all_skipped = total + ran, all_skipped + skipped
            if code or not ran:
                failed.append(name)
    print(f"Ran {total} tests in {time.monotonic() - start:.1f}s ({len(files)} files)", file=sys.stderr)
    if failed or not files:
        print(f"FAILED: {', '.join(failed) or 'no test files'}", file=sys.stderr)
        return 1
    print(f"OK (skipped={all_skipped})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
