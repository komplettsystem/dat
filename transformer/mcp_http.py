"""The MCP server over HTTP (Streamable HTTP), for customers whose agent connects to an address instead of starting a program on their own computer.

One server for all customers. Every request must carry a customer's bearer token, the same one the HTTP API takes, checked by the same code with the
same limit on wrong guesses; the customer of the token is the only one the tools see (mcp_server.current_customer). The administrator's token and a script's
`push` token are refused: this door is for an agent that reads and runs a customer's own jobs. Each request stands alone (stateless), so there is no
session that could carry one customer's identity into another's call.
"""
import json
import threading

from mcp.server.transport_security import TransportSecuritySettings

from .api import Api, fingerprint
from .mcp_server import build_server, current_customer

PATH = "/mcp"


def make_app(api: Api):
    """The ASGI app: the token check in front of the MCP server."""
    server = build_server(api.svc, hosted=True)
    # The Host header is not checked: the address is ours and every call needs a bearer token, which a web page cannot add to a request it sends from a visitor's browser.
    inner = server.streamable_http_app(streamable_http_path=PATH, stateless_http=True, json_response=True,
                                       transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    async def reply(send, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return await inner(scope, receive, send)  # the start and end of the server itself
        if scope["path"] != PATH:
            return await reply(send, 404, {"error": f"no route {scope['path']}"})
        if scope["method"] != "POST":  # there is no stream the server could push to: a GET would only hold a connection open for nothing
            return await reply(send, 405, {"error": "this address takes POST only", "code": "method_not_allowed"})
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        who, refused = api.check(headers.get("authorization"), fingerprint((scope.get("client") or ("",))[0], headers.get("x-forwarded-for"), headers.get("user-agent")))
        if refused:
            return await reply(send, *refused)
        role, customer, token_scope, _ = who
        if role != "customer" or token_scope != "customer" or not customer:
            return await reply(send, 403, {"error": "this address takes a customer's own token; the administrator's token and a push token are refused here", "code": "token_scope"})
        reset = current_customer.set(customer)
        try:
            await inner(scope, receive, send)
        finally:
            current_customer.reset(reset)

    return app


def start(api: Api, host: str, port: int):
    """Serves the MCP address in a thread of this process, so it shares the service with the HTTP API: the same limit on runs at one time, the same files."""
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(make_app(api), host=host, port=port, log_level="warning", lifespan="on"))
    server.thread = threading.Thread(target=server.run, daemon=True)
    server.thread.start()
    return server
