"""Command line: run a job or an explicit run, look at status, handle flags, serve the API or the MCP server."""
import argparse
import json
import os
import sys
from pathlib import Path

from .jobs import Job
from .service import Service, Settings
from .engine import Engine
from .llm import make_llm
from .schemas import build_spec
from .sources import Source, layout_options
from .storage import Storage
from .store import Store


def load_dotenv(path: str = ".env") -> None:
    """Read KEY=VALUE lines from a local, git-ignored .env. A variable already in the environment wins."""
    f = Path(path)
    if not f.exists():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def _print_run(r: dict) -> int:
    print(f"status: {r['status']}  version: {r['version']}  model calls: {r['model_calls']}  cost: ${r['cost_usd']:.4f}  rows: {r['rows']}")
    if r["merge"]:
        m = r["merge"]
        print(f"merge: {m['rows'] - m['unmatched']} of {m['rows']} rows found a partner; {m['duplicate_keys']} duplicate keys in the other source (first one used)")
    if r["output"]:
        print(f"output: {r['output']}")
    for key, n in sorted(r["extension_counts"].items()):
        print(f"  {key}: {n} rows")
    if r["flags_considered"]:
        print(f"consumer flags the model looked at: {r['flags_considered']}")
        for fid, said in (r.get("flag_findings") or {}).items():
            print(f"  flag {fid}: {said}")
    if r["stopped"]:
        print(f"stopped: {r['stopped']}")
    for note in r.get("notes") or []:
        print(note)
    if r["status"] == "matched":
        print(f"waiting for approval: mapping version {r['version']} is saved, not locked, and nothing was written. Run again with --approve {r['version']} (same --file options) to use it.")
        for m in r.get("mapping") or []:
            checks = f"  (filled {m['fill']:.0%}, valid {m['valid']:.0%})" if "fill" in m else ""
            print(f"  {m['field']}: {m['how']}{checks}")
        preview = r.get("preview") or {}
        for row in preview.get("rows", [])[:3]:
            print("  row:", dict(zip(preview["columns"], row)))
    for n, problem in enumerate(r["problems"], 1):
        print(f"{n}. {problem}")
    if r["review"]:
        print(f"review report: {r['review']}")
    if r["error"]:
        print(r["error"], file=sys.stderr)
    return 0 if r["status"] in ("reused", "locked_new", "matched") else 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = {"run", "jobs", "purge", "token", "invite", "status", "review", "flag", "flags", "close-flag", "export-flags", "import-flags", "serve", "mcp", "run-due", "schedule", "mapping"}
    if not commands & set(argv) and {"--schema", "--source"} & set(argv):
        argv.insert(0, "run")  # the original form: python -m transformer --schema ... --source ...
    def common(defaults: bool) -> argparse.ArgumentParser:
        c = argparse.ArgumentParser(add_help=False)  # these options may stand before or after the command
        d = (lambda v: v) if defaults else (lambda v: argparse.SUPPRESS)
        c.add_argument("--config", default=d("config.toml"))
        c.add_argument("--config-dir", default=d("config"))
        c.add_argument("--store", default=d("store"))
        c.add_argument("--state", default=d("state"))
        c.add_argument("--out", default=d("out"), help="a folder or a URI such as s3://bucket/prefix")
        return c

    p = argparse.ArgumentParser(prog="transformer", parents=[common(True)])
    sub = p.add_subparsers(dest="cmd", required=True)
    shared = common(False)

    r = sub.add_parser("run", help="run a job (config/jobs/<job>.json), or an explicit run with --schema and --source", parents=[shared])
    r.add_argument("job", nargs="?")
    r.add_argument("--schema")
    r.add_argument("--customer")
    r.add_argument("--file", action="append", metavar="FEED=UPLOAD", help="run a job on this upload for the feed, instead of the one it names (repeat for each feed)")
    r.add_argument("--review", action="store_true", help="when a new or changed mapping is needed, make it, show it and stop: nothing is locked or written until it is approved")
    r.add_argument("--approve", type=int, metavar="VERSION", help="lock the mapping of this version, made with --review, and write the output")
    r.add_argument("--rematch", action="store_true", help="fit the mapping to a file whose columns differ from the saved one (otherwise a run stops and says what differs)")
    r.add_argument("--source", action="append", metavar="NAME=PATH_OR_URI",
                   help="a file, a glob, or a folder/prefix; local or s3://, gs://, az://; .gz .bz2 .xz .zst .zip are unpacked")
    sub.add_parser("jobs", help="list jobs", parents=[shared])
    tk = sub.add_parser("token", help="issue, list or revoke a customer's access tokens (no logins: a token is how a customer, a script or an agent identifies itself)", parents=[shared])
    tk.add_argument("action", choices=["create", "list", "revoke", "rotate", "revoke-all"])
    tk.add_argument("target", nargs="?", help="the customer (create, revoke-all; list, optionally) or the token id (revoke, rotate)")
    tk.add_argument("--scope", default="customer", choices=["customer", "push"], help="push: a token that can only upload, start a run and read its state, for a script")
    tk.add_argument("--label", default="", help="what the token is for, for example 'sales sheet script'")
    iv = sub.add_parser("invite", help="invite a customer: prints a one-time link to send; opening it and pressing one button shows the customer a token once", parents=[shared])
    iv.add_argument("action", choices=["create", "list", "revoke", "requests", "done"])
    iv.add_argument("target", nargs="?", help="the customer (create; list, optionally), the invitation id (revoke) or the request id (done). `requests` lists who asked for an invitation on the page")
    iv.add_argument("--scope", default="customer", choices=["customer", "push"])
    iv.add_argument("--label", default="", help="what the token will be for")
    iv.add_argument("--new", action="store_true", help="create the customer if it does not exist yet")
    iv.add_argument("--hours", type=float, default=72, help="how long the link works (default 72, at most 720)")
    iv.add_argument("--base-url", default=os.environ.get("TRANSFORMER_PUBLIC_URL", ""), help="the address customers use, for example https://api.example.com (or set TRANSFORMER_PUBLIC_URL)")
    sub.add_parser("purge", help="delete uploads, held outputs, review details and flag examples older than their retention", parents=[shared])
    sub.add_parser("run-due", help="run the jobs whose schedule says they are due (start this from cron or an orchestrator)", parents=[shared])
    sc = sub.add_parser("schedule", help="set a job's schedule, or remove it with --clear", parents=[shared])
    sc.add_argument("job")
    sc.add_argument("text", nargs="?", help='for example "daily 03:00 Europe/Rome", "weekly mon 03:00", "every 6h", "hourly"')
    sc.add_argument("--clear", action="store_true")
    mp = sub.add_parser("mapping", help="a job's locked mapping in plain words (show), what changed between two versions (diff), or go back to an older version (rollback), or accept the values that moved in the last run (accept)", parents=[shared])
    mp.add_argument("action", choices=["show", "diff", "rollback", "accept"])
    mp.add_argument("job")
    mp.add_argument("versions", nargs="*", help="show: an optional version; diff: two versions (old new); rollback: the version to use again")
    for name, helptext in (("status", "status of a job"), ("review", "latest review report of a job")):
        sub.add_parser(name, help=helptext, parents=[shared]).add_argument("job")

    f = sub.add_parser("flag", help="flag a problem with the output of a field", parents=[shared])
    f.add_argument("customer")
    f.add_argument("schema")
    f.add_argument("field")
    f.add_argument("note")
    f.add_argument("--kind", default="wrong_value")
    f.add_argument("--row", metavar="FIELD=VALUE", help="the row you mean, for example id=A-1000")
    f.add_argument("--reporter", default="cli")
    f.add_argument("--job", help="the job whose output it is; not needed when the customer has only one job for that schema")
    fl = sub.add_parser("flags", help="list flags", parents=[shared])
    fl.add_argument("--customer")
    fl.add_argument("--schema")
    fl.add_argument("--status")
    fl.add_argument("--job")
    c = sub.add_parser("close-flag", help="close a flag", parents=[shared])
    c.add_argument("id", type=int)
    c.add_argument("status", choices=("resolved", "dismissed"))
    c.add_argument("--note", default="")
    ex = sub.add_parser("export-flags", help="write flags as jsonl, to share or commit", parents=[shared])
    ex.add_argument("path")
    im = sub.add_parser("import-flags", help="add the flags of a jsonl file (the export format, or examples/flags.example.jsonl)", parents=[shared])
    im.add_argument("path")
    sv = sub.add_parser("serve", help="start the HTTP API (needs TRANSFORMER_API_TOKEN)", parents=[shared])
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--mcp-port", type=int, default=0, help="also serve the MCP server over HTTP on this port (needs the mcp extra); the proxy sends /mcp here")
    sv.add_argument("--scheduler", action="store_true", help="also run due jobs, checking every --scheduler-interval seconds")
    sv.add_argument("--scheduler-interval", type=int, default=60)
    sub.add_parser("mcp", help="start the MCP server on stdio (see transformer/mcp_server.py for the environment switches)", parents=[shared])

    args = p.parse_args(argv)
    load_dotenv()
    settings = Settings(args.config_dir, args.config, args.store, args.state, args.out)
    if args.cmd == "mcp":
        os.environ.update(TRANSFORMER_CONFIG_DIR=args.config_dir, TRANSFORMER_CONFIG_PATH=args.config, TRANSFORMER_STORE_DIR=args.store,
                          TRANSFORMER_STATE_DIR=args.state, TRANSFORMER_OUT_DIR=args.out)
        from .mcp_server import main as mcp_main
        mcp_main()
        return 0
    svc = Service(settings)

    if args.cmd == "run":
        if args.job:
            return _print_run(svc.run_job(args.job, rematch=args.rematch, files=dict(f.partition("=")[::2] for f in args.file) if args.file else None,
                                         review=args.review, approve=args.approve))
        if not (args.schema and args.source):
            p.error("give a job name, or --schema and at least one --source")
        spec = build_spec(args.config_dir, args.schema, args.customer)
        storage = Storage(svc.cfg.storage_options)
        sources = {}
        for item in args.source:
            name, _, path = item.partition("=")
            sources[name] = Source(name, path, storage, None, layout_options(spec.rules.sources.get(name)))
        llm = make_llm(svc.cfg)
        engine = Engine(llm, svc.cfg, svc.store, args.out, storage, svc.flags, rematch=args.rematch)
        (res,) = engine.process_batch([(spec, sources)])
        for task, t in llm.by_task.items():
            usage = f"{t['in']} in / {t['out']} out tokens  ${t['cost']:.4f}" if svc.cfg.provider == "openrouter" else "plan usage"
            print(f"  {task}: {t['model']}  {t['calls']} calls  {usage}")
        rec = {"status": res.status, "version": res.version, "model_calls": res.llm_calls, "cost_usd": res.cost_usd, "rows": res.rows_out,
               "merge": res.merge, "output": res.output_path, "extension_counts": res.extension_counts, "flags_considered": res.flags_considered, "flag_findings": res.flag_findings,
               "stopped": res.stopped, "problems": res.report.problems if res.report else [],
               "review": str(res.review_path) if res.review_path else None, "error": res.error, "notes": res.notes}
        return _print_run(rec)
    if args.cmd == "jobs":
        for j in svc.jobs():
            print(f"{j['job']}: customer {j['customer']}, schema {j['schema']}, sources {', '.join(j['sources'])}, " + (f"schedule {j['schedule']}" if j["schedule"] else "WARNING no schedule set"))
    elif args.cmd == "run-due":
        res = svc.run_due()
        for rec in res["ran"]:
            print(f"ran {rec['job']}: {rec['status']}, {rec['rows']} rows, ${rec['cost_usd']:.4f}")
        for name in res["not_due"]:
            print(f"not due: {name}")
        for name in res["busy"]:
            print(f"already running: {name}")
        for w in res["warnings"]:
            print(f"WARNING: {w}")
        return 1 if any(rec["status"] not in ("reused", "locked_new") for rec in res["ran"]) else 0
    elif args.cmd == "token":
        if args.action == "create":
            if not args.target:
                p.error("give the customer")
            made = svc.create_token(args.target, args.scope, args.label)
            print(json.dumps(made, indent=2))
        elif args.action == "list":
            for x in svc.list_tokens(args.target):
                print(f"{x['id']} {x['customer']} [{x['scope']}] {x['label'] or '-'}  created {x['created_at']}  last used {x['last_used_at'] or 'never'}" + ("  REVOKED" if x["revoked_at"] else ""))
        elif args.action == "revoke-all":
            if not args.target:
                p.error("give the customer")
            print(json.dumps(svc.tokens.revoke_all(args.target), indent=2))
        else:
            if not (args.target or "").isdigit():
                p.error("give the token id")
            print(json.dumps(svc.rotate_token(int(args.target)) if args.action == "rotate" else svc.revoke_token(int(args.target)), indent=2))
    elif args.cmd == "invite":
        if args.action == "create":
            if not args.target:
                p.error("give the customer")
            made = svc.create_invitation(args.target, args.scope, args.label, args.hours, args.new)
            link = (args.base_url.rstrip("/") + made["path"]) if args.base_url else made["path"] + "   (put the service address in front of this)"
            if made.get("new_customer"):
                print(f"Made the account {made['customer']}.")
            print(f"Invitation {made['id']} for {made['customer']} ({made['scope']}), valid until {made['expires_at']}.\nSend this link; it works once and is not shown again:\n\n  {link}\n")
        elif args.action == "list":
            for x in svc.tokens.invitations(args.target):
                print(f"{x['id']} {x['customer']} [{x['scope']}] {x['label'] or '-'}  {x['status']}  expires {x['expires_at']}"
                      + (f"  confirmed notice v{x['accepted_version']} at {x['accepted_at']}" if x.get("accepted_version") is not None else ""))
        elif args.action == "requests":
            asked = svc.invitation_requests()
            for x in asked:
                print(f"{x['id']}  {x['email']}  asked {x['requested_at']}")
            print(f"{len(asked)} waiting. Invite someone with `invite create <customer>`, then `invite done <id>` deletes the request." if asked else "no requests waiting")
        elif args.action == "done":
            if not (args.target or "").isdigit():
                p.error("give the request id")
            print(json.dumps(svc.request_handled(int(args.target)), indent=2))
        else:
            if not (args.target or "").isdigit():
                p.error("give the invitation id")
            print(json.dumps(svc.tokens.revoke_invitation(int(args.target)), indent=2))
    elif args.cmd == "purge":
        print(json.dumps(svc.purge(), indent=2))
    elif args.cmd == "schedule":
        if not args.clear and not args.text:
            p.error("give a schedule, or --clear")
        print(json.dumps(svc.set_schedule(args.job, None if args.clear else args.text), indent=2))
    elif args.cmd == "status":
        print(json.dumps(svc.status(args.job), indent=2, ensure_ascii=False))
    elif args.cmd == "mapping":
        want = {"show": (0, 1), "diff": (2, 2), "rollback": (1, 1), "accept": (0, 0)}[args.action]
        if not want[0] <= len(args.versions) <= want[1]:
            p.error(f"mapping {args.action} takes {'one or no version' if args.action == 'show' else 'two versions' if args.action == 'diff' else 'no version' if args.action == 'accept' else 'one version'}")
        try:
            if args.action == "show":
                view = svc.mapping_view(args.job, args.versions[0] if args.versions else None)
                print(f"Version {view['version']} of {view['versions']} (in use: {view['locked_version']})\n{view['text']}")
            elif args.action == "diff":
                res = svc.mapping_diff(args.job, *args.versions)
                print("\n".join(res["changes"]) if res["changes"] else f"versions {res['from']} and {res['to']} read the same")
            elif args.action == "accept":
                res = svc.accept_values(args.job)
                print(f"The values seen in the last run are accepted for version {', '.join(map(str, res['accepted_versions']))}. Later files are compared with them.")
            else:
                res = svc.rollback_mapping(args.job, args.versions[0])
                print(f"Version {res['locked_version']} is in use again (it was {res['was']}). The next run uses it.")
        except (ValueError, FileNotFoundError) as e:
            print(e, file=sys.stderr)
            return 1
    elif args.cmd == "review":
        rv = svc.review(args.job)
        print(rv["text"] + (f"\n--- details, held until they expire ---\n{rv['details']}" if rv and rv.get("details") else "") if rv else "no review report")
    elif args.cmd == "flag":
        key = args.row.split("=", 1) if args.row else (None, None)
        print(json.dumps(svc.add_flag(args.customer, args.schema, args.field, args.note, args.kind, key[0], key[1], None, args.reporter, args.job), indent=2))
    elif args.cmd == "flags":
        for x in svc.list_flags(args.customer, args.schema, args.status, args.job):
            print(f"{x['id']} [{x['status']}] {x['customer']}/{x['job'] or '-'}/{x['schema_id']} {x['field']} ({x['kind']}): {x['note']}")
    elif args.cmd == "close-flag":
        print(json.dumps(svc.close_flag(args.id, args.status, args.note), indent=2))
    elif args.cmd == "export-flags":
        print(f"{svc.flags.export(args.path)} flags written to {args.path}")
    elif args.cmd == "import-flags":
        fields = {s["schema"]: set(svc.describe_schema(s["schema"])["fields"]) for s in svc.schemas()}
        print(f"{svc.flags.import_file(args.path, fields)} flags added")
    elif args.cmd == "serve":
        from .api import serve
        serve(svc, args.host, args.port, args.scheduler_interval if args.scheduler else None, args.mcp_port or None)
    return 0
