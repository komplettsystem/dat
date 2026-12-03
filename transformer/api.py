"""A small HTTP API over the service layer, using only the standard library.

Authentication is a bearer token. `TRANSFORMER_API_TOKEN` is the administrator token: everything. Consumers get one token per
customer in `TRANSFORMER_API_CUSTOMER_TOKENS="acme:<token>,beta:<token>"`: they can read the status of their own jobs and
file and list flags for their own customer, nothing else. The server starts only with an administrator token and listens on
127.0.0.1 unless told otherwise; put TLS in front of it (a reverse proxy) before exposing it.
"""
import hmac
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import legal, sample
from .instructions import AGENT_INSTRUCTIONS
from .ratelimit import FailureLimiter
from .plans import PlanLimit
from .schemas import ConfigError
from .service import Busy, Service

MAX_BODY = 1_000_000
WEB = Path(__file__).parent / "web"
PAGES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/claim.js": ("claim.js", "text/javascript; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8"),
         "/request": ("request.html", "text/html; charset=utf-8"), "/request.js": ("request.js", "text/javascript; charset=utf-8"),
         "/imprint": ("imprint.html", "text/html; charset=utf-8"), "/privacy": ("privacy.html", "text/html; charset=utf-8"),
         "/admin": ("admin.html", "text/html; charset=utf-8"), "/admin.js": ("admin.js", "text/javascript; charset=utf-8")}  # the page holds nothing: the administrator token unlocks what it calls
REQUEST_PAGES = ("request.html", "request.js")  # served only when the operator has switched the invitation form on
MAX_REQUEST_BODY = 2048  # the invitation form is public: its body is an address and a hidden field, so a small cap
REQUEST_ANSWER = "Your request is saved. If it is accepted, the invitation link is sent to that address by hand, which can take a few days. Nothing is sent automatically."
# The pages hold no data and need no token. They load only their own script and style, talk only to this server, and cannot be framed; the
# referrer is dropped so an invitation link in the address bar is not sent anywhere.
PAGE_HEADERS = {"Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-Frame-Options": "DENY"}
# what a `push` token (a script that sends data) may call; uploading is handled with the file routes below
PUSH_ROUTES = {("POST", r"/jobs/([^/]+)/run"), ("GET", r"/runs/([^/]+)"), ("GET", r"/usage")}
PUSH_REFUSAL = {"error": "this token can only upload files, start a run, and read a run's state and the usage", "code": "token_scope", "limit": "token_scope"}
DRAIN_LIMIT = 32 * 1_048_576  # an upload that is refused early is still read this far, so the client sees the answer and not a reset connection


def parse_customer_tokens(text: str) -> dict[str, str]:
    """'acme:tok1,beta:tok2' -> {'tok1': 'acme', 'tok2': 'beta'}"""
    out = {}
    for item in filter(None, (text or "").split(",")):
        name, _, token = item.partition(":")
        if not name or len(token) < 16:
            raise ValueError("each customer token must look like name:token with a token of at least 16 characters")
        out[token] = name
    return out


def need(body: dict, *keys: str) -> list:
    """Required body fields, as a 400 and not a 404 when one is missing."""
    missing = [k for k in keys if k not in body]
    if missing:
        raise ValueError(f"missing field {', '.join(missing)}")
    return [body[k] for k in keys]


class Api:
    def __init__(self, service: Service, admin_token: str, customer_tokens: dict[str, str] | None = None):
        if not admin_token or len(admin_token) < 16:
            raise ValueError("an administrator token of at least 16 characters is required")
        self.svc, self.admin_token, self.customer_tokens = service, admin_token, customer_tokens or {}
        self.limiter = FailureLimiter()
        self.request_limiter = FailureLimiter(max_failures=5, window=3600.0)  # tries at the invitation form, per network address (not per user agent, which a sender chooses)
        self.public_url = os.environ.get("TRANSFORMER_PUBLIC_URL", "").rstrip("/")  # the address customers use; invitations are printed as links on it

    def role(self, header: str | None):
        if not header or not header.startswith("Bearer "):
            return None
        token = header[7:].strip()
        if hmac.compare_digest(token, self.admin_token):
            return ("admin", None, "customer", None)
        for t, customer in self.customer_tokens.items():
            if hmac.compare_digest(token, t):
                return ("customer", customer, "customer", None)
        found = self.svc.tokens.lookup(token)  # issued tokens: revocable, with a scope
        return ("customer", found["customer"], found["scope"], found["id"]) if found else None

    # ---- routes: (method, pattern, who may call) -> function(role_customer, match, query, body)
    def page(self, path: str) -> tuple[str, bytes] | None:
        """(content type, bytes) of the upload page, the invitation page, the request page or their script and style, else None."""
        if path in PAGES:
            name, ctype = PAGES[path]
        elif re.fullmatch(r"/invite/inv_[A-Za-z0-9_-]+", path):
            name, ctype = "claim.html", "text/html; charset=utf-8"
        else:
            return None
        enabled = self.requests_on()
        if name in REQUEST_PAGES and not enabled:
            return None
        data = (WEB / name).read_bytes()
        if name in legal.FILLED_PAGES:
            data = legal.fill(data.decode(), self.svc.cfg).encode()
        if name == "request.html":
            data = data.replace(b"{{days}}", f"{self.svc.cfg.invitation_request_days:g}".encode())
        elif name == "index.html":
            data = data.replace(b"<!--request-link-->", b' Or <a href="/request">ask for one here</a>.' if enabled else legal.mailto_hint().encode())  # a mail link while the form is off
        return ctype, data

    def requests_on(self) -> bool:
        """The invitation form is on when the operator switched it on and the imprint details it needs are set (see legal.py)."""
        return self.svc.cfg.invitation_requests and legal.complete()

    def request_invitation(self, body: dict, client: str) -> tuple[int, dict]:
        """Public: a person asks for an invitation. Every try counts against the sender's network address, the answer is the same for a new and a
        known address, and a filled hidden field (a program, not a person) gets the same answer and nothing is stored."""
        if not self.requests_on():
            return 404, {"error": "no route POST /invitation-requests"}
        ip = client.split("|", 1)[0]
        wait = self.request_limiter.wait(ip)
        if wait:
            return 429, {"error": "too many requests from your address; try again later", "code": "too_many_requests", "limit": "too_many_requests", "retry_after_seconds": wait}
        self.request_limiter.fail(ip)
        if body.get("website"):
            return 202, {"ok": True, "message": REQUEST_ANSWER}
        try:
            status = self.svc.request_invitation(body.get("email"))
        except ValueError as e:
            return 400, {"error": str(e)}
        if status == "full":
            return 503, {"error": "This service is not taking new requests right now. Try again tomorrow.", "code": "requests_full"}
        return 202, {"ok": True, "message": REQUEST_ANSWER}

    def too_many(self, client: str) -> tuple[int, dict] | None:
        wait = self.limiter.wait(client)
        if wait:
            return 429, {"error": "too many wrong tokens or links from your address; wait before trying again", "code": "too_many_failures", "limit": "too_many_failures", "retry_after_seconds": wait}
        return None

    def check(self, header: str | None, client: str):
        """((role, customer, scope, token id), None) for a good token, else (None, (status, answer)).

        A good token is always served, so one misbehaving client can never lock out customers who send the right token. Wrong tokens count
        against the sender's fingerprint (its address and its user agent), and a fingerprint with too many of them is answered with 429."""
        who = self.role(header)
        if who is not None:
            return who, None
        blocked = self.too_many(client)
        if blocked:
            return None, blocked
        self.limiter.fail(client)
        return None, (401, {"error": "missing or wrong bearer token"})

    def claim(self, code: str, client: str, body: dict | None = None) -> tuple[int, dict]:
        """Public: turn an invitation into a token. The person must first confirm the notice about the language model (`accept` = the notice's
        version); without it nothing is looked up, so the invitation stays usable and no guess is counted. A right code is always honoured; wrong codes
        count against the sender's fingerprint like wrong tokens."""
        accepted = (body or {}).get("accept")
        if isinstance(accepted, bool) or accepted != legal.NOTICE_VERSION:  # the number of the notice, not `true`
            return 400, {"error": "Please read what happens with your data and confirm that you agree to it, then try again.", "code": "consent_needed", "notice_version": legal.NOTICE_VERSION}
        try:
            return 201, self.svc.tokens.claim(code, legal.NOTICE_VERSION)
        except KeyError as e:
            blocked = self.too_many(client)
            if blocked:
                return blocked
            self.limiter.fail(client)
            return 404, {"error": str(e.args[0])}
        except ValueError as e:
            return 400, {"error": str(e)}

    def handle(self, method: str, path: str, query: dict, body: dict, header: str | None, client: str = "") -> tuple[int, dict]:
        if path == "/health":
            return 200, {"ok": True}
        if method == "POST" and path == "/invitation-requests":
            return self.request_invitation(body, client)
        claim = re.fullmatch(r"/invite/([^/]+)/claim", path) if method == "POST" else None
        if claim:
            return self.claim(claim.group(1), client, body)
        who, refused = self.check(header, client)
        if refused:
            return refused
        role, scope, kind, token_id = who
        try:
            for (m, pattern, admin_only), fn in self.routes().items():
                match = re.fullmatch(pattern, path)
                if m == method and match:
                    if admin_only and role != "admin":
                        return 403, {"error": "this needs the administrator token"}
                    if kind == "push" and (m, pattern) not in PUSH_ROUTES:
                        return 403, PUSH_REFUSAL
                    code, payload = fn(scope, match, query, body)
                    if kind == "push" and method == "GET" and path.startswith("/runs/") and code == 200:
                        payload = self.svc.for_push(payload)
                    return code, payload
            if method == "POST" and path == "/tokens/rotate":  # replace the token this request was made with
                if kind == "push":
                    return 403, PUSH_REFUSAL
                if token_id is None:
                    return 400, {"error": "this token is set in the server's settings, not issued: ask the operator for a new one"}
                return 201, self.svc.rotate_token(token_id, scope)
            return 404, {"error": f"no route {method} {path}"}
        except (Busy, PlanLimit, KeyError, FileNotFoundError, ConfigError, ValueError) as e:
            return self.error(e)

    @staticmethod
    def error(e: Exception) -> tuple[int, dict]:
        if isinstance(e, Busy):
            return 409, {"error": str(e)}
        if isinstance(e, PlanLimit):  # waiting fixes a quota (429 and a retry time); only another plan fixes the rest (403)
            return (429 if e.retry_after is not None else 403), e.as_dict()
        if isinstance(e, (KeyError, FileNotFoundError)):
            return 404, {"error": str(e).strip("'\"")}
        return 400, {"error": str(e)}  # ConfigError, ValueError

    def _job_of(self, scope, name: str):
        """The job, for a request. A customer token gets "not found" for a job that is not its own and for one that does not exist, and never a file path."""
        try:
            job = self.svc.job(name)
        except ConfigError:
            if scope is not None:
                raise KeyError("not found") from None
            raise
        self._own(scope, job.customer)
        return job

    def _own(self, scope, customer: str):
        if scope is not None and scope != customer:
            raise KeyError("not found")  # a customer token never learns what other customers have

    def routes(self):
        s = self.svc
        return {
            ("GET", r"/schemas", False): lambda sc, m, q, b: (200, {"schemas": s.schemas(sc)}),
            ("GET", r"/schemas/([^/]+)", False): lambda sc, m, q, b: (200, s.describe_schema(m.group(1), sc)),
            ("POST", r"/schemas/draft", False): self._draft_schema,
            ("PUT", r"/schemas/([^/]+)", False): self._put_schema,
            ("DELETE", r"/schemas/([^/]+)", False): self._delete_schema,
            ("GET", r"/customers", True): lambda sc, m, q, b: (200, {"customers": s.customers()}),
            ("POST", r"/customers", True): lambda sc, m, q, b: (201, s.create_customer(need(b, "customer")[0], b.get("description", ""))),
            ("PUT", r"/customers/([^/]+)/rules", True): lambda sc, m, q, b: (200, s.set_customer_rules(m.group(1), b)),
            ("GET", r"/jobs", False): lambda sc, m, q, b: (200, {"jobs": [self._public(j, sc) for j in s.jobs() if sc in (None, j["customer"])]}),
            ("POST", r"/jobs", False): self._create_job,
            ("DELETE", r"/jobs/([^/]+)", False): self._delete_job,
            ("GET", r"/jobs/([^/]+)/status", False): self._job_status,
            ("PUT", r"/jobs/([^/]+)/schedule", False): self._set_schedule,
            ("POST", r"/jobs/([^/]+)/accept", False): self._accept_values,
            ("PUT", r"/jobs/([^/]+)/pins/([^/]+)", False): self._put_pin,
            ("DELETE", r"/jobs/([^/]+)/pins/([^/]+)", False): self._delete_pin,
            ("GET", r"/jobs/([^/]+)/mapping", False): self._mapping,
            ("GET", r"/jobs/([^/]+)/mapping/diff", False): self._mapping_diff,
            ("POST", r"/jobs/([^/]+)/mapping/rollback", True): lambda sc, m, q, b: (200, s.rollback_mapping(m.group(1), need(b, "version")[0])),
            ("GET", r"/jobs/([^/]+)/review", True): lambda sc, m, q, b: (200, s.review(m.group(1)) or {"text": None}),
            ("POST", r"/jobs/([^/]+)/run", False): self._run_job,
            ("GET", r"/runs/([^/]+)", False): self._run_state,
            ("GET", r"/usage", False): self._usage,
            ("POST", r"/invitations", True): self._create_invitation,
            ("GET", r"/invitations", True): lambda sc, m, q, b: (200, {"invitations": s.tokens.invitations(q.get("customer", [None])[0])}),
            ("DELETE", r"/invitations/(\d+)", True): lambda sc, m, q, b: (200, s.tokens.revoke_invitation(int(m.group(1)))),
            ("GET", r"/invitation-requests", True): lambda sc, m, q, b: (200, {"requests": s.invitation_requests()}),
            ("DELETE", r"/invitation-requests/(\d+)", True): lambda sc, m, q, b: (200, s.request_handled(int(m.group(1)))),
            ("POST", r"/tokens", False): self._create_token,
            ("POST", r"/tokens/(\d+)/rotate", False): lambda sc, m, q, b: (201, s.rotate_token(int(m.group(1)), sc)),
            ("GET", r"/tokens", False): lambda sc, m, q, b: (200, {"tokens": s.list_tokens(self._customer(sc, q))}),
            ("DELETE", r"/tokens/(\d+)", False): lambda sc, m, q, b: (200, s.revoke_token(int(m.group(1)), sc)),
            ("GET", r"/uploads", False): lambda sc, m, q, b: (200, {"uploads": s.list_uploads(self._customer(sc, q))}),
            ("DELETE", r"/uploads/([^/]+)", False): lambda sc, m, q, b: (200, s.delete_upload(self._customer(sc, q), m.group(1))),
            ("GET", r"/outputs", False): lambda sc, m, q, b: (200, {"outputs": s.list_outputs(self._customer(sc, q))}),
            ("POST", r"/flags", False): self._add_flag,
            ("GET", r"/flags", False): self._list_flags,
            ("POST", r"/flags/(\d+)/close", True): lambda sc, m, q, b: (200, s.close_flag(int(m.group(1)), need(b, "status")[0], b.get("note", ""))),
        }

    @staticmethod
    def _public(job: dict, scope) -> dict:
        """A customer sees what its job is called and does, and which uploaded files it reads, not where our storage is."""
        return job if scope is None else Service.job_for_customer(job)

    def _create_job(self, scope, m, q, b):
        """The administrator writes a job file in config/ for any customer. A customer makes a job of its own: {"job": name, "schema": id,
        "sources": {"feed": "uploaded file name"}}; it is called <customer>--<name> and kept outside git."""
        if scope is None:
            return 201, self.svc.create_job(*need(b, "job", "customer", "schema", "sources"), b.get("output"), b.get("schedule", ""), b.get("description", ""))
        name, schema, sources = need(b, "job", "schema", "sources")
        return 201, self.svc.create_customer_job(scope, name, schema, sources, b.get("description", ""), b.get("output"))

    def _put_schema(self, scope, m, q, b):
        """A customer adds or replaces a target schema of its own (the body is the schema; its `schema` field may be left out and then is the name in the path)."""
        if scope is None:
            raise ValueError("the administrator edits the files in config/schemas")
        if b.get("schema", m.group(1)) != m.group(1):
            raise ValueError("the schema name in the body differs from the one in the address")
        return 200, self.svc.put_customer_schema(scope, {**b, "schema": m.group(1)})

    def _draft_schema(self, scope, m, q, b):
        """A customer asks for a draft schema from an example file it has uploaded: {"upload": file name, "schema": name, "kind": "leads"}. Nothing is saved."""
        if scope is None:
            raise ValueError("the administrator edits the files in config/schemas")
        upload, name = need(b, "upload", "schema")
        return 200, self.svc.draft_customer_schema(scope, upload, name, b.get("kind", "catalog"), b.get("description", ""))

    def _delete_schema(self, scope, m, q, b):
        if scope is None:
            raise ValueError("the administrator edits the files in config/schemas")
        return 200, self.svc.delete_customer_schema(scope, m.group(1))

    def _delete_job(self, scope, m, q, b):
        """A customer deletes a job it made itself."""
        if scope is None:
            raise ValueError("the administrator removes a job by deleting its file in config/jobs")
        self._job_of(scope, m.group(1))
        return 200, self.svc.delete_customer_job(scope, m.group(1))

    def _job_status(self, scope, m, q, b):
        self._job_of(scope, m.group(1))
        status = self.svc.status(m.group(1))
        return 200, status if scope is None else self.svc.for_customer(status)

    def _mapping(self, scope, m, q, b):
        """The job's locked mapping in plain words. A customer reads only its own jobs' mappings."""
        self._job_of(scope, m.group(1))
        return 200, self.svc.mapping_view(m.group(1), q.get("version", [None])[0])

    def _mapping_diff(self, scope, m, q, b):
        self._job_of(scope, m.group(1))
        return 200, self.svc.mapping_diff(m.group(1), q.get("from", [None])[0], q.get("to", [None])[0])

    def _run_job(self, scope, m, q, b):
        """A customer starts its own job, under its plan's limits; the administrator is not limited."""
        self._job_of(scope, m.group(1))
        if not isinstance(b.get("rematch", False), bool):
            raise ValueError("rematch must be true or false")
        return 202, {"run_id": self.svc.start_run(m.group(1), enforce=scope is not None, output_format=b.get("format"), rematch=b.get("rematch", False), files=b.get("files"),
                                                  review=b.get("review", False), approve=b.get("approve"))}

    def _run_state(self, scope, m, q, b):
        state = self.svc.run_state(m.group(1))
        self._job_of(scope, state["job"])
        return 200, state if scope is None else self.svc.for_customer(state)

    @staticmethod
    def _customer(scope, q) -> str:
        """The customer a request is about: a customer token's own, or the one the administrator names with ?customer=."""
        customer = scope or q.get("customer", [None])[0]
        if customer is None:
            raise ValueError("customer is required")
        return customer

    def _create_invitation(self, scope, m, q, b):
        """The administrator invites a customer: the answer holds a link to send, once. The customer opens it and presses one button to get a token."""
        if not isinstance(b.get("create_customer", False), bool):
            raise ValueError("create_customer must be true or false")
        made = self.svc.create_invitation(need(b, "customer")[0], b.get("scope", "customer"), b.get("label", ""), b.get("hours", 72), b.get("create_customer", False))
        if self.public_url:
            made["url"] = self.public_url + made["path"]
        return 201, made

    def _create_token(self, scope, m, q, b):
        """A customer makes tokens for itself (a `push` token for a script, say); the administrator names the customer in the body."""
        customer = scope or need(b, "customer")[0]
        return 201, self.svc.create_token(customer, b.get("scope", "customer"), b.get("label", ""))

    def _usage(self, scope, m, q, b):
        return 200, self.svc.usage_report(self._customer(scope, q))

    def _put_pin(self, scope, m, q, b):
        """A customer changes where one field of its own job comes from: {"feed", "column"}, or {"empty": true}. No steps are taken from the caller."""
        self._job_of(scope, m.group(1))
        extra = set(b) - {"feed", "column", "empty"}
        if extra:
            raise ValueError(f"unknown {sorted(extra)}: a change names a feed and a column, or empty true")
        if not isinstance(b.get("empty", False), bool):
            raise ValueError("empty must be true or false")
        return 200, self.svc.set_job_pin(m.group(1), m.group(2), b.get("feed"), b.get("column"), b.get("empty", False))

    def _accept_values(self, scope, m, q, b):
        self._job_of(scope, m.group(1))
        return 200, self.svc.accept_values(m.group(1))

    def _delete_pin(self, scope, m, q, b):
        self._job_of(scope, m.group(1))
        return 200, self.svc.clear_job_pin(m.group(1), m.group(2))

    def _set_schedule(self, scope, m, q, b):
        """A customer sets the schedule of its own job; "schedule": null removes it (and the job is then reported as unscheduled)."""
        self._job_of(scope, m.group(1))
        if "schedule" not in b:
            raise ValueError("missing field schedule")
        return 200, self.svc.set_schedule(m.group(1), b["schedule"], as_customer=scope is not None)

    def _add_flag(self, scope, m, q, b):
        customer = b.get("customer", scope)
        if customer is None:
            raise ValueError("customer is required")
        self._own(scope, customer)
        schema, fld, note = need(b, "schema", "field", "note")
        flag = self.svc.add_flag(customer, schema, fld, note, b.get("kind", "wrong_value"), b.get("row_key_field"),
                                 b.get("row_key_value"), b.get("example"), b.get("reporter", f"api:{scope or 'admin'}"), b.get("job"))
        return 201, flag

    def _list_flags(self, scope, m, q, b):
        customer = q.get("customer", [scope])[0] if scope is None else scope
        if scope is not None and q.get("customer", [scope])[0] != scope:
            raise KeyError("not found")
        return 200, {"flags": self.svc.list_flags(customer, q.get("schema", [None])[0], q.get("status", [None])[0], q.get("job", [None])[0])}


def fingerprint(ip: str, forwarded: str | None, user_agent: str | None) -> str:
    """Who a request counts as for the limit on wrong guesses: its address plus its user agent, so two customers behind one office address or one proxy are
    counted apart as soon as their programs differ. Behind the trusted proxy the address is the one it saw."""
    if os.environ.get("TRANSFORMER_TRUSTED_PROXY") == "1" and forwarded:
        ip = forwarded.split(",")[-1].strip()
    return ip + "|" + (user_agent or "")[:120]


def make_server(api: Api, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _client(self) -> str:
            """The request's fingerprint for the limit on wrong guesses: its address plus its user agent, so two customers behind one office address
            or one proxy are counted apart as soon as their programs differ."""
            return fingerprint(self.client_address[0], self.headers.get("X-Forwarded-For"), self.headers.get("User-Agent"))

        def _raw(self, method, url, name):
            """File transfer: PUT /uploads/<name> with the file as the body, GET /outputs/<name> returns the file."""
            who, refused = api.check(self.headers.get("Authorization"), self._client())
            if refused:
                return self._send(*refused)
            length = int(self.headers.get("Content-Length") or 0)
            if who[2] == "push" and method == "GET":
                return self._send(403, PUSH_REFUSAL)
            try:
                customer = api._customer(who[1], parse_qs(url.query))
                if method == "GET":
                    path = api.svc.output_file(customer, name)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(path.stat().st_size))
                    self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
                    self.end_headers()
                    with open(path, "rb") as f:
                        shutil.copyfileobj(f, self.wfile)
                    return None
                if self.headers.get("Content-Length") is None:
                    return self._send(411, {"error": "send the file with a Content-Length"})
                return self._send(201, api.svc.save_upload(customer, name, self.rfile, length))
            except (Busy, PlanLimit, KeyError, FileNotFoundError, ConfigError, ValueError) as e:
                if method == "PUT":  # the body was not (fully) read: read and drop what we reasonably can, so the answer reaches the client
                    left = length
                    while left > 0 and length - left < DRAIN_LIMIT:
                        left -= len(self.rfile.read(min(1 << 20, left)) or b"\0" * left)
                return self._send(*api.error(e))

        def _do(self, method):
            url = urlparse(self.path)
            if method == "GET" and (page := api.page(url.path)):
                self.send_response(200)
                self.send_header("Content-Type", page[0])
                self.send_header("Content-Length", str(len(page[1])))
                for k, v in PAGE_HEADERS.items():
                    self.send_header(k, v)
                self.end_headers()
                return self.wfile.write(page[1])
            if method == "GET" and url.path in ("/sample-catalog.csv", "/sample-catalog-changed.csv"):  # public like the pages: made-up data for a first try, the same for everyone (transformer/sample.py)
                changed = url.path.endswith("-changed.csv")
                data = sample.changed_catalog_csv() if changed else sample.catalog_csv()
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{sample.CHANGED_FILE_NAME if changed else sample.FILE_NAME}"')
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                return self.wfile.write(data)
            if method == "GET" and url.path == "/llms.txt":  # public: it says how to behave, and holds nothing about any customer
                data = AGENT_INSTRUCTIONS.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            raw = re.fullmatch(r"/(uploads|outputs)/([^/]+)", url.path)
            if raw and (method, raw.group(1)) in (("PUT", "uploads"), ("GET", "outputs")):
                return self._raw(method, url, unquote(raw.group(2)))
            length = int(self.headers.get("Content-Length") or 0)
            if length > (MAX_REQUEST_BODY if url.path == "/invitation-requests" else MAX_BODY):
                return self._send(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"error": "the body must be a JSON object"})
            try:
                code, payload = api.handle(method, url.path, parse_qs(url.query), body, self.headers.get("Authorization"), self._client())
            except KeyError as e:  # a required field missing from the body
                code, payload = 400, {"error": f"missing field {e}"}
            self._send(code, payload)

        def _send(self, code, payload):
            data = json.dumps(payload, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if code == 429 and "retry_after_seconds" in payload:
                self.send_header("Retry-After", str(payload["retry_after_seconds"]))
            self.end_headers()
            self.wfile.write(data)

        do_GET = lambda self: self._do("GET")
        do_POST = lambda self: self._do("POST")
        do_PUT = lambda self: self._do("PUT")
        do_DELETE = lambda self: self._do("DELETE")

        def log_message(self, *args):  # the default log would print the request line; keep tokens and queries out of logs
            pass

    return ThreadingHTTPServer((host, port), Handler)


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def check_provider_for_host(provider: str, host: str) -> None:
    """The claude-cli provider runs the local `claude` command on the operator's own plan, for developing. A service that other people can
    reach would send their data through that plan, which nobody told them and which the notice does not name: it is refused there."""
    if provider == "claude-cli" and host not in LOOPBACK_HOSTS:
        raise SystemExit(f"provider claude-cli is for your own computer; this service listens on {host}, where others can reach it. Use provider openrouter in config.toml, or serve on 127.0.0.1")


def serve(service: Service, host: str, port: int, scheduler_interval: int | None = None, mcp_port: int | None = None) -> None:
    check_provider_for_host(service.cfg.provider, host)
    api = Api(service, os.environ.get("TRANSFORMER_API_TOKEN", ""), parse_customer_tokens(os.environ.get("TRANSFORMER_API_CUSTOMER_TOKENS", "")))
    server = make_server(api, host, port)
    if mcp_port:
        from .mcp_http import start
        start(api, host, mcp_port)
        print(f"MCP over HTTP on http://{host}:{mcp_port}/mcp  (a customer's token, like the API)", flush=True)
    print(f"API on http://{host}:{port}  (customers with tokens: {sorted(set(api.customer_tokens.values())) or 'none'})", flush=True)
    def sweep():
        while True:
            try:
                res = service.purge()
                if any(res.values()):
                    print(f"purge: {res}", flush=True)
            except Exception as e:  # keep the purge alive; the next round tries again
                print(f"purge error: {type(e).__name__}: {e}", flush=True)
            time.sleep(900)
    threading.Thread(target=sweep, daemon=True).start()
    if scheduler_interval:
        def tick():
            while True:
                try:
                    res = service.run_due()
                    for rec in res["ran"]:
                        print(f"scheduler: ran {rec['job']}: {rec['status']}", flush=True)
                    for w in res["warnings"]:
                        print(f"scheduler warning: {w}", flush=True)
                except Exception as e:  # keep the scheduler alive; the failure is printed and the run log has the details
                    print(f"scheduler error: {type(e).__name__}: {e}", flush=True)
                time.sleep(scheduler_interval)
        threading.Thread(target=tick, daemon=True).start()
    server.serve_forever()
