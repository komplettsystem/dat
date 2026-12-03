"""An MCP server (stdio) over the service layer, for agents that use the data or run the pipeline.

By default it offers what a data consumer needs: see jobs and their status, read a schema, flag a problem, list flags.
`TRANSFORMER_MCP_ADMIN=1` adds the tools that start runs (which can cost model calls) and change files in the config
directory. `TRANSFORMER_MCP_CUSTOMER=<name>` limits every tool to one customer, like a customer token on the HTTP API.
"""
import base64
import contextvars
import functools
import io
import os

import anyio

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .instructions import AGENT_INSTRUCTIONS
from .plans import PlanLimit
from .schemas import ConfigError
from .service import Busy, Service, Settings
from .storage import describe


current_customer: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_customer", default=None)  # the customer of the request being served, set by mcp_http for each request


def build_server(service: Service, admin: bool = False, customer: str | None = None, hosted: bool = False) -> MCPServer:
    """`hosted`: one server for every customer, over HTTP (mcp_http.py). The customer is the one whose token came with the request, never the administrator, and
    a call that arrives without one is refused, not answered as if no customer were set."""
    if hosted and (admin or customer is not None):
        raise ValueError("a hosted server serves customers by their tokens: neither admin nor a fixed customer")
    scoped = customer is not None or hosted
    mcp = MCPServer("data-transformer", instructions=AGENT_INSTRUCTIONS)

    def me() -> str | None:
        if not hosted:
            return customer
        who = current_customer.get()
        if who is None:
            raise ToolError("no customer for this request")  # fails closed: an unset customer would read as the unscoped server
        return who

    def tool():
        """Register a tool whose expected failures (unknown job, bad field, not yours) come back as readable messages."""
        def register(fn):
            @functools.wraps(fn)
            def wrapped(*a, **kw):
                try:
                    return fn(*a, **kw)
                except PlanLimit as e:
                    raise ToolError(f"{e.code} ({e.limit}): {e}" + (f" Retry in {e.retry_after} seconds." if e.retry_after is not None else "")) from e
                except (ConfigError, ValueError, KeyError, FileNotFoundError, Busy) as e:
                    raise ToolError(str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)) from e
            if hosted:  # a run takes minutes: it must not hold up the other customers' calls
                @functools.wraps(wrapped)
                async def in_thread(*a, **kw):
                    return await anyio.to_thread.run_sync(functools.partial(wrapped, *a, **kw))  # the thread keeps this request's customer
                return mcp.tool()(in_thread)
            return mcp.tool()(wrapped)
        return register

    def own(job_name: str) -> None:
        if me() is None:
            return
        try:
            mine = service.job(job_name).customer == me()
        except ConfigError:
            mine = False  # an unknown job and someone else's look the same, and the error carries no file path
        if not mine:
            raise KeyError(f"no job {job_name!r}")

    @tool()
    def list_jobs() -> list[dict]:
        """List the jobs (a customer's feeds, target schema, output) you can see."""
        return [j if me() is None else service.job_for_customer(j) for j in service.jobs() if me() in (None, j["customer"])]

    @tool()
    def job_status(job: str) -> dict:
        """Status of a job: the locked mapping version, the last run (status, rows, problems, model cost), open flags, latest review."""
        own(job)
        status = service.status(job)
        return status if me() is None else service.for_customer(status)

    @tool()
    def list_schemas() -> list[dict]:
        """List the target schemas (Google, Meta and own definitions) with vertical and number of fields."""
        return service.schemas(me())

    @tool()
    def describe_schema(schema: str) -> dict:
        """Fields, types, required flags and vocabularies of one target schema."""
        return service.describe_schema(schema, me())

    @tool()
    def flag_issue(customer_name: str, schema: str, field: str, note: str, kind: str = "wrong_value",
                   row_key_field: str | None = None, row_key_value: str | None = None, reporter: str = "mcp", job: str | None = None) -> dict:
        """Report that a field of the output looks wrong or has degraded. kind: wrong_value, missing_value, wrong_format, degraded, other.
        job is the job whose output it is; it can be left out when the customer has only one job for that schema.
        Give row_key_field and row_key_value (for example id and A-1000) so the pipeline can look at that row's source values. The next
        run shows the flag to the model and rechecks the mapping."""
        if me() is not None and customer_name != me():
            raise KeyError("not found")
        return service.add_flag(customer_name, schema, field, note, kind, row_key_field, row_key_value, None, reporter, job)

    @tool()
    def list_flags(customer_name: str | None = None, schema: str | None = None, status: str | None = None, job: str | None = None) -> list[dict]:
        """List flags, optionally for one customer, schema, job or status (open, resolved, dismissed)."""
        return service.list_flags(me() if me() is not None else customer_name, schema, status, job)

    if admin or scoped:  # a mapping holds the customer's own value tables, so the unscoped default server does not show it
        @tool()
        def describe_mapping(job: str, version: int | None = None) -> dict:
            """How a job's files are turned into the target layout, in words: for each target field the column it comes from and what is done to it,
            and which fields stay empty. Use it to judge the automatic mapping before relying on its output, or to explain it to your user. Without
            a version it is the one in use; `versions` lists the others."""
            own(job)
            return service.mapping_view(job, version)

        @tool()
        def mapping_changes(job: str, old: int, new: int) -> dict:
            """What differs between two versions of a job's mapping, field by field."""
            own(job)
            return service.mapping_diff(job, old, new)

        @tool()
        def set_schedule(job: str, schedule: str | None) -> dict:
            """Set when a job runs, for example "daily 03:00 Europe/Rome" or "weekly mon 03:00"; null removes it, after which the job is reported as
            unscheduled. A job that reads uploaded files cannot be scheduled (uploads are deleted after about a day); it needs a data source that stays, your own s3://, gs:// or az:// storage. Customers can schedule at most one run a day; more frequent schedules are set by an administrator. The change is written to
            the job's file for a person to commit."""
            own(job)
            return service.set_schedule(job, schedule, as_customer=not admin)

    if scoped and not admin:
        @tool()
        def create_job(name: str, schema: str, sources: dict, description: str = "", output: str | None = None) -> dict:
            """Make a job of your own: a target schema (see list_schemas) and the file it reads, for example sources {"catalog": "catalog.csv"} where
            catalog.csv is a file you upload. The job is called <your customer>--<name>. The plan limits how many jobs you may have. Cloud storage
            (s3://, gs://, az://) is allowed only on plans that include it."""
            return service.create_customer_job(me(), name, schema, sources, description, output)

        @tool()
        def delete_job(job: str) -> dict:
            """Delete a job you made yourself."""
            own(job)
            return service.delete_customer_job(me(), job)

        @tool()
        def put_schema(schema: dict) -> dict:
            """Add a target schema of your own, or replace one you added: {"schema": "my_leads", "kind": "leads" (or catalog, events), "description": "...",
            "fields": {"email": {"type": "string", "required": true}, "status": {"type": "enum", "values": ["new", "won"]}}}. Field types: string, number,
            integer, boolean, enum, url, datetime, date, money, json. No patterns (regular expressions) in your own schema. Then make a job that uses it."""
            return service.put_customer_schema(me(), schema)

        @tool()
        def draft_schema_from_example(upload: str, schema: str, kind: str = "catalog", description: str = "") -> dict:
            """Draft a target schema from an example file you uploaded (csv, tsv, json, jsonl, xlsx or parquet) that looks like the result you want: its
            columns, each with a type guessed from the first rows. Nothing is saved. Show the draft to your user, fix names and types with them, then
            save it with put_schema. kind is catalog, events or leads."""
            return service.draft_customer_schema(me(), upload, schema, kind, description)

        @tool()
        def delete_schema(schema: str) -> dict:
            """Delete a schema you added. Refused while one of your jobs uses it."""
            return service.delete_customer_schema(me(), schema)

    @tool()
    def usage(customer_name: str | None = None) -> dict:
        """What a customer has used this day and month, its limits, what is left and when they reset. Call this before run_job, and do not
        retry a run that was refused: quota_exceeded says when it can run again, not_in_plan means a different plan is needed."""
        name = me() if me() is not None else customer_name
        if name is None:
            raise ValueError("customer_name is required")
        return service.usage_report(name)

    def who(customer_name: str | None) -> str:
        name = me() if me() is not None else customer_name
        if name is None:
            raise ValueError("customer_name is required")
        return name

    if admin or scoped:  # files move only for a named customer: the unscoped default server must not read anyone's outputs
        @tool()
        def upload_text(name: str, content: str, customer_name: str | None = None) -> dict:
            """Upload a text file (csv, jsonl or json, for example name "catalog.csv") for a customer's job to read as upload://catalog.csv. A new
            upload replaces one of the same name (the answer says `replaced`). Files are deleted after a day or so; the plan limits the size. Larger files go over the HTTP API."""
            data = content.encode("utf-8")
            return service.save_upload(who(customer_name), name, io.BytesIO(data), len(data))

        @tool()
        def upload_base64(name: str, data_base64: str, customer_name: str | None = None) -> dict:
            """Upload a binary file given as base64, for example an .xlsx workbook or a .parquet file, which upload_text cannot carry. Use it for small
            files; larger ones go over the HTTP API. The plan's file size limit applies."""
            data = base64.b64decode(data_base64, validate=True)
            return service.save_upload(who(customer_name), name, io.BytesIO(data), len(data))

        @tool()
        def list_uploads(customer_name: str | None = None) -> list[dict]:
            """The uploaded files held for a customer, with size and when each is deleted."""
            return service.list_uploads(who(customer_name))

        @tool()
        def delete_upload(name: str, customer_name: str | None = None) -> dict:
            """Delete one uploaded file now (list_uploads shows the names). An upload under a name that is already held replaces the file, so delete it first only if
            you want the name free, or upload under a new name instead. Jobs that read it, and results already made, stay."""
            return service.delete_upload(who(customer_name), name)

        @tool()
        def list_outputs(customer_name: str | None = None) -> list[dict]:
            """The output files held for download, with size and when each is deleted."""
            return service.list_outputs(who(customer_name))

        @tool()
        def get_output_base64(name: str, customer_name: str | None = None, max_bytes: int = 5_000_000) -> dict:
            """Read any output file, including parquet and xlsx, as base64. Files over max_bytes are refused: download those over the HTTP API."""
            path = service.output_file(who(customer_name), name)
            if path.stat().st_size > max_bytes:
                raise ValueError(f"{name} is {path.stat().st_size} bytes, more than {max_bytes}; download it over the HTTP API (GET /outputs/{name})")
            return {"name": name, "bytes": path.stat().st_size, "data_base64": base64.b64encode(path.read_bytes()).decode()}

        @tool()
        def get_output_text(name: str, customer_name: str | None = None, max_chars: int = 100000) -> dict:
            """Read an output file as text (csv or jsonl outputs; parquet is binary and goes over the HTTP API)."""
            path = service.output_file(who(customer_name), name)
            compression, fmt = describe(path.name)
            if compression or fmt not in ("csv", "jsonl", "json"):
                raise ValueError(f"{name} is a binary or compressed file; download it over the HTTP API (GET /outputs/{name})")
            text = path.read_text(encoding="utf-8")
            return {"name": name, "text": text[:max_chars], "truncated": len(text) > max_chars}

    if admin or scoped:
        @tool()
        def run_job(job: str, output_format: str | None = None, rematch: bool = False, files: dict | None = None, review: bool = False, approve: int | None = None) -> dict:
            """Run a job now and return the run record. A new file structure uses the model; a structure already seen costs nothing. If the columns of the file
            differ from the ones the saved mapping reads, the answer has status needs_match and `notes` saying what differs: nothing was run. Run again with
            rematch=true to fit the mapping to the file (the model starts from the saved mapping; it uses a little model budget). files runs the job on uploads of your choice for this run, {feed: upload name}
            (list_uploads shows what you sent), instead of the file name the job was made with; the answer's `report` names a file next to the output, readable with get_output_text.
            To have a person look at a new or changed mapping before anything is written, set review=true: when a mapping has to be made, the answer has status matched, the mapping in
            plain words with how well the sample fares, and the first rows of the result, and nothing is locked or written. Run again with approve set to the version it names to lock that mapping
            and write the output (with the same files).
            Under a customer the plan's limits apply (see usage); the same input again returns the earlier result and is not counted. output_format (csv, xlsx,
            jsonl or parquet) is for this run only; without it the customer's default applies, which is csv unless set otherwise."""
            own(job)
            record = service.run_job(job, enforce=not admin, output_format=output_format, rematch=rematch, files=files, review=review, approve=approve)
            return record if admin else service.for_customer(record)

    if admin or scoped:
        @tool()
        def pin_field(job: str, field: str, feed: str | None = None, column: str | None = None, empty: bool = False) -> dict:
            """Change where one field of a job you made yourself comes from: the column of the file it should be filled from (feed names the file, as the job calls it),
            or empty=true to leave it empty. Only a feed and a column are taken; the steps the mapping already had for the field stay. The change holds for this job until
            unpin_field. After it, run the job with review=true to see the mapping with the change applied."""
            own(job)
            return service.set_job_pin(job, field, feed, column, empty)

        @tool()
        def accept_values(job: str) -> dict:
            """Say that the values which moved in the last run of a job are right (prices that rose, a new season). Later files are compared with them and no model is asked.
            Use it when a run answers values_moved with can_accept true and the person agrees."""
            own(job)
            return service.accept_values(job)

        @tool()
        def unpin_field(job: str, field: str) -> dict:
            """Undo a change made with pin_field."""
            own(job)
            return service.clear_job_pin(job, field)

    if admin:
        @tool()
        def get_review(job: str) -> dict | None:
            """The latest review report of a job: what failed and which file a person should edit."""
            own(job)
            return service.review(job)

        @tool()
        def rollback_mapping(job: str, version: int) -> dict:
            """Use an older version of a job's mapping again from the next run on."""
            own(job)
            return service.rollback_mapping(job, version)

        @tool()
        def close_flag(flag_id: int, status: str, note: str = "") -> dict:
            """Close a flag as resolved or dismissed, with a note."""
            return service.close_flag(flag_id, status, note)

        @tool()
        def list_customers() -> list[dict]:
            """Customers, their jobs and open flag counts."""
            return service.customers()

        @tool()
        def create_customer(name: str, description: str = "") -> dict:
            """Create config/customers/<name>.json. A person commits it."""
            return service.create_customer(name, description)

        @tool()
        def set_customer_rules(name: str, rules: dict) -> dict:
            """Set top-level keys (hints, pins, synonyms, merge, enrichment, notes, sources, description) of a customer's rules file; null removes a key.
            The whole config is checked and the file restored if anything is inconsistent. A person reviews and commits the change."""
            return service.set_customer_rules(name, rules)

        @tool()
        def create_job(name: str, customer_name: str, schema: str, sources: dict, output: str | None = None, schedule: str = "", description: str = "") -> dict:
            """Create config/jobs/<name>.json: the feeds (one or two, name -> path or URI), the schema and the output of a customer's job."""
            return service.create_job(name, customer_name, schema, sources, output, schedule, description)

    return mcp


def main() -> None:
    settings = Settings(**{k: v for k, v in (("config_dir", os.environ.get("TRANSFORMER_CONFIG_DIR")), ("store_dir", os.environ.get("TRANSFORMER_STORE_DIR")),
                                              ("state_dir", os.environ.get("TRANSFORMER_STATE_DIR")), ("out_dir", os.environ.get("TRANSFORMER_OUT_DIR")),
                                              ("config_path", os.environ.get("TRANSFORMER_CONFIG_PATH"))) if v})
    build_server(Service(settings), os.environ.get("TRANSFORMER_MCP_ADMIN") == "1", os.environ.get("TRANSFORMER_MCP_CUSTOMER")).run()
