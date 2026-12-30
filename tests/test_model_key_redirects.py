"""The model key goes only to the provider address fixed in the code."""

import asyncio
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import threading

import httpx
import pytest

from evals.grounding.model_task import FreeModelClient, ModelRunError
from src.core import jev_gateway
from src.core.opencode_client import ModelSelection
from src.core.paid_verification import PaidVerificationError, _verify_metadata

KEY = "test-only-key"
LABELS = ("relevant", "insufficient_evidence")


async def check_paid_metadata(transport) -> None:
    evidence = {"keySha256": hashlib.sha256(KEY.encode()).hexdigest()}
    await _verify_metadata({}, evidence, KEY, transport)


async def ask_the_gateway(transport=None, **options):
    return await jev_gateway.execute_decision_batches(
        [(b"{}", (0,))],
        api_key=KEY,
        labels=LABELS,
        timeout=5.0,
        transport=transport,
        **options,
    )


async def run_an_evaluation(transport) -> None:
    client = FreeModelClient(
        api_key=KEY, variant="baseline", max_tokens=100, transport=transport
    )
    await client.generate(
        system_prompt="system",
        user_prompt="sources",
        model=ModelSelection(provider_id="openrouter", model_id="example/model:free"),
    )


@pytest.mark.parametrize(
    ("send", "refusal"),
    [
        (check_paid_metadata, PaidVerificationError),
        (ask_the_gateway, jev_gateway.DecisionError),
        (run_an_evaluation, ModelRunError),
    ],
)
@pytest.mark.parametrize(
    "location", ["https://openrouter.ai/moved", "https://elsewhere.example/moved"]
)
def test_a_redirect_is_refused_and_never_followed(send, refusal, location):
    requests = []

    def redirect(request):
        requests.append(request)
        if request.url.path == "/moved":
            return httpx.Response(200, json={})
        return httpx.Response(307, headers={"Location": location})

    with pytest.raises(refusal):
        asyncio.run(send(httpx.MockTransport(redirect)))
    assert [request.url.host for request in requests] == ["openrouter.ai"]
    assert requests[0].url.path != "/moved"
    assert requests[0].headers["authorization"] == f"Bearer {KEY}"


@pytest.fixture
def servers() -> Iterator[list[tuple[str, list[str]]]]:
    """Two local servers that give a valid decision and record each request."""
    answer = {
        "type": "choice",
        "choice": "relevant",
        "probabilities": {"relevant": 1.0, "insufficient_evidence": 0.0},
    }
    body = json.dumps(
        {"model": jev_gateway.MODEL, "answers": {"article_0": answer}}
    ).encode()
    running, started = [], []
    for _ in range(2):
        seen: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            requests = seen

            def do_POST(self):  # noqa: N802
                self.requests.append(self.headers["Authorization"])
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        running.append((server, thread))
        started.append((f"http://127.0.0.1:{server.server_port}", seen))
    yield started
    for server, thread in running:
        server.shutdown()
        thread.join()
        server.server_close()


def test_the_gateway_ignores_a_proxy_of_the_environment(monkeypatch, servers):
    (provider, sent), (proxy, proxied) = servers
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy)
        monkeypatch.setenv(name.lower(), proxy)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    result = asyncio.run(ask_the_gateway(endpoint=f"{provider}/decisions"))
    assert [decision.label for decision in result.decisions] == ["relevant"]
    assert (sent, proxied) == ([f"Bearer {KEY}"], [])
