"""The MCP server over HTTP: every call needs a customer's own token, and the tools see that customer and nobody else. The MCP client library of the
`mcp` package talks to the real address, as an agent would."""
import asyncio
import json
import socket
import unittest
import urllib.error
import urllib.request

from mcp.client import Client  # noqa: F401  (the in-process client, for the fail-closed test)
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp import ClientSession

from tests.test_service import ApiBase
from transformer import mcp_http
from transformer.mcp_server import build_server, current_customer


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class McpOverHttp(ApiBase):
    def setUp(self):
        super().setUp()
        self.port = free_port()
        self.mcp = mcp_http.start(self.api, "127.0.0.1", self.port)
        self.addCleanup(self.stop)
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        for _ in range(100):  # the listener starts in a thread
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.1).close()
                break
            except OSError:
                asyncio.run(asyncio.sleep(0.05))

    def stop(self):
        self.mcp.should_exit = True
        self.mcp.thread.join(10)

    def tool(self, token, name, args=None):
        async def go():
            async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http, streamable_http_client(self.url, http_client=http) as (r, w, *_):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    result = await session.call_tool(name, args or {})
                    return result.is_error, [c.text for c in result.content]
        return asyncio.run(go())

    def post(self, token=None, method="POST", path="/mcp"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}' if method == "POST" else None,
                                     headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)


class TestWhoMayCall(McpOverHttp):
    def test_a_call_without_a_token_or_with_a_wrong_one_is_refused(self):
        self.assertEqual(self.post()[0], 401)
        self.assertEqual(self.post("wrong-token-0123456789")[0], 401)

    def test_the_administrator_token_and_a_push_token_are_refused_here(self):
        push = self.svc.create_token("acme", "push")["token"]
        for token in (self.ADMIN, push):
            with self.subTest(token=token[:5]):
                code, answer = self.post(token)
                self.assertEqual((code, answer["code"]), (403, "token_scope"))

    def test_only_post_to_the_one_path_is_answered(self):
        self.assertEqual(self.post(self.ACME, method="GET")[0], 405)
        self.assertEqual(self.post(self.ACME, path="/other")[0], 404)

    def test_wrong_tokens_count_like_on_the_api_and_the_limit_answers_429(self):
        codes = [self.post(f"wrong-token-{i:016d}")[0] for i in range(35)]
        self.assertEqual(codes[0], 401)
        self.assertIn(429, codes)  # the same limiter as the HTTP API
        self.assertEqual(self.post(self.ACME)[0] in (200, 415, 400, 406), True)  # a good token is still served


class TestWhatACustomerSees(McpOverHttp):
    def test_each_customer_sees_only_its_own_jobs_and_files(self):
        error, texts = self.tool(self.ACME, "list_jobs")
        self.assertFalse(error)
        self.assertIn("acme_catalog", " ".join(texts))
        error, texts = self.tool(self.BETA, "list_jobs")
        self.assertFalse(error)
        self.assertNotIn("acme_catalog", " ".join(texts))
        self.assertEqual(json.loads(self.tool(self.ACME, "usage")[1][0])["customer"], "acme")
        self.assertEqual(json.loads(self.tool(self.BETA, "usage")[1][0])["customer"], "beta")
        self.tool(self.ACME, "upload_text", {"name": "mine.csv", "content": "a;b\n1;2\n"})
        self.assertIn("mine.csv", " ".join(self.tool(self.ACME, "list_uploads")[1]))
        self.assertNotIn("mine.csv", " ".join(self.tool(self.BETA, "list_uploads")[1]))

    def test_one_customer_cannot_name_a_job_of_another(self):
        error, texts = self.tool(self.BETA, "job_status", {"job": "acme_catalog"})
        self.assertTrue(error)
        self.assertIn("no job", " ".join(texts))

    def test_no_tool_that_works_for_an_administrator_only_is_offered(self):
        async def names():
            async with create_mcp_http_client(headers={"Authorization": f"Bearer {self.ACME}"}) as http, streamable_http_client(self.url, http_client=http) as (r, w, *_):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    return {t.name for t in (await session.list_tools()).tools}
        offered = asyncio.run(names())
        for admin_only in ("create_customer", "set_customer_rules", "list_customers", "rollback_mapping", "close_flag"):
            self.assertNotIn(admin_only, offered)
        for customer_tool in ("list_jobs", "upload_text", "run_job", "create_job", "usage"):
            self.assertIn(customer_tool, offered)


class TestSeveralCustomersAtOnce(McpOverHttp):
    def test_a_slow_call_does_not_hold_up_another_customers_and_each_call_keeps_its_customer(self):
        import threading
        import time
        entered, gate, seen = threading.Event(), threading.Event(), {}
        real = self.svc.usage_report

        def slow(customer):
            seen[customer] = True
            if customer == "acme":
                entered.set()
                gate.wait(8)  # a run that takes its time
            return real(customer)
        self.svc.usage_report = slow
        first = {}
        thread = threading.Thread(target=lambda: first.update(answer=self.tool(self.ACME, "usage")))
        thread.start()
        self.assertTrue(entered.wait(5))
        started = time.monotonic()
        error, texts = self.tool(self.BETA, "usage")  # while acme's call is still running
        waited = time.monotonic() - started
        gate.set()
        thread.join(10)
        self.assertLess(waited, 4)  # not queued behind it
        self.assertEqual(json.loads(texts[0])["customer"], "beta")
        self.assertEqual(json.loads(first["answer"][1][0])["customer"], "acme")


class TestTheServerFailsClosed(unittest.TestCase):
    def test_a_hosted_server_never_answers_as_the_unscoped_one(self):
        from tests.test_service import Base
        base = Base()
        base.setUp()
        try:
            server = build_server(base.svc, hosted=True)

            async def call():
                async with Client(server) as client:
                    return await client.call_tool("list_jobs", {})
            self.assertEqual(current_customer.get(), None)
            result = asyncio.run(call())
            self.assertTrue(result.is_error)  # refused, not answered with every customer's jobs
            self.assertIn("no customer", result.content[0].text)
        finally:
            base._tmp.cleanup()

    def test_a_hosted_server_takes_neither_admin_nor_a_fixed_customer(self):
        from tests.test_service import Base
        base = Base()
        base.setUp()
        try:
            for kw in ({"admin": True}, {"customer": "acme"}):
                with self.subTest(kw=kw), self.assertRaises(ValueError):
                    build_server(base.svc, hosted=True, **kw)
        finally:
            base._tmp.cleanup()
