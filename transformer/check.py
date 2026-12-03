"""python3 -m transformer.check [config_dir] [--list]: validate schemas, vocabularies and customer rules."""
import json
import sys
from pathlib import Path

from .jobs import list_jobs
from .schemas import check_config


def overview(config_dir: Path) -> list[str]:
    rows = ["| schema | vertical | family | kind | fields | required | unverified notes |", "|---|---|---|---|---|---|---|"]
    for path in sorted((config_dir / "schemas").glob("*.json")):
        d = json.loads(path.read_text())
        req = sum(1 for f in d["fields"].values() if f.get("required"))
        rows.append(f"| {d['schema']} | {d['vertical']} | {d['family']} | {d['kind']} | {len(d['fields'])} | {req} | {len(d.get('unverified', []))} |")
    rows += ["", "| vocabulary | kind | entries |", "|---|---|---|"]
    for path in sorted((config_dir / "vocabularies").glob("*.json")):
        d = json.loads(path.read_text())
        rows.append(f"| {d['name']} | {d['kind']} | {len(d['values']) if 'values' in d else 'pattern'} |")
    return rows


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    config_dir = Path(args[0] if args else "config")
    if "--list" in sys.argv:
        print("\n".join(overview(config_dir)))
        return 0
    errors = check_config(config_dir)
    for n, e in enumerate(errors, 1):
        print(f"{n}. {e}")
    if not errors:
        for job in list_jobs(config_dir):
            for w in job.warnings():
                print(f"warning: {w}")
    print("config ok" if not errors else f"{len(errors)} problem(s)")
    return 1 if errors else 0


sys.exit(main())
