"""Conservative CI path selection and tracked-artifact hygiene."""
import os
import re
import subprocess
import sys
from pathlib import PurePosixPath

JOBS = ("terraform", "python", "powershell")
PRIVATE = re.compile(
    r"(^|/)(private|\.aws|\.terraform)(/|$)|(^|/)\.env($|\.)|"
    r"\.tfstate($|\.)|\.tfplan$|\.tfvars(\.json)?$|\.sqlite3($|-)|"
    r"\.(pem|key|gguf|jsonl)$|(^|/)credentials",
    re.IGNORECASE,
)


def select(paths):
    selected = set()
    for path in paths:
        if path.startswith(".github/") or path in ("ci-local.ps1", ".gitignore", ".gitattributes"):
            return set(JOBS)
        if path == "terraform.tfvars.example":
            selected.add("terraform")
        elif path in (".terraform.lock.hcl", "chat_template.py", "models/server-flags.json") or path.endswith((".tf", ".tf.json", ".tftest.hcl", ".tftpl")):
            selected.update(("terraform", "python"))
        elif path.endswith(".ps1"):
            selected.add("powershell")
        elif path.endswith(".py") or path.startswith(("models/", "evaluation/", "tests/")):
            selected.add("python")
        elif path.endswith(".md") or path.startswith("docs/"):
            continue
        else:
            return set(JOBS)
    return selected


def tracked_guard():
    records = subprocess.check_output(["git", "ls-tree", "-r", "-z", "HEAD"]).split(b"\0")
    for record in filter(None, records):
        meta, name = record.split(b"\t", 1)
        path = os.fsdecode(name)
        if meta.split()[0] in (b"120000", b"160000"):
            raise ValueError("Tracked symlink or submodule is unsupported")
        if PRIVATE.search(path) and PurePosixPath(path).name != "credentials.example":
            raise ValueError("Tracked private artifact; inspect the committed tree locally")


def main():
    tracked_guard()
    base = os.environ.get("CI_BASE_SHA", "")
    selected = set(JOBS)
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" and re.fullmatch(r"[a-f0-9]{40}", base):
        try:
            raw = subprocess.check_output(
                ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
                stderr=subprocess.DEVNULL,
            )
            selected = select(os.fsdecode(p) for p in raw.split(b"\0") if p)
        except subprocess.CalledProcessError:
            pass  # Unknown baseline: run every check.
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for name in JOBS:
            output.write(f"{name}={'true' if name in selected else 'false'}\n")
    print("Selected checks:", ", ".join(sorted(selected)) or "documentation-only")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print("CI scope/guard failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
