"""Tests for the public-address guard, using real sockets on loopback."""

from __future__ import annotations

import gzip
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from webcrawl_mcp import netguard, scraper
from webcrawl_mcp.netguard import BlockedAddressError, is_public_address


@pytest.fixture
def server():
    """Loopback server recording paths; routes maps path to (status, headers, body)."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.server.hits.append(self.path)
            status, headers, body = self.server.routes.get(self.path, (200, {}, b"ok"))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass  # client hung up early, as the size-limit test expects

        def log_message(self, *args) -> None:
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    httpd.hits, httpd.routes = [], {}
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def fake_dns(monkeypatch):
    """Answer lookups from a dict, and treat 127.0.0.1 as public so a test
    server can stand in for a site on the internet."""
    table: dict[str, list[str]] = {}
    lookups: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        lookups.append(host)
        return table[host]

    monkeypatch.setattr(netguard, "resolve", resolve)
    monkeypatch.setattr(
        netguard,
        "is_public_address",
        lambda address: address == "127.0.0.1" or is_public_address(address),
    )
    table["lookups"] = lookups
    return table


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "0.0.0.0", "10.0.0.5", "172.16.0.1", "192.168.1.1",
        "169.254.169.254", "100.64.0.1", "224.0.0.1", "255.255.255.255",
        "::", "::1", "fe80::1", "fc00::1", "fec0::1", "ff02::1",
        "::ffff:127.0.0.1", "::127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1",
    ],
)
def test_non_public_addresses(address):
    assert not is_public_address(address)


@pytest.mark.parametrize(
    "address",
    ["93.184.215.14", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"],
)
def test_public_addresses(address):
    assert is_public_address(address)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "2130706433", "127.1"])
async def test_loopback_blocked_before_connecting(server, host):
    with pytest.raises(BlockedAddressError):
        await scraper.fetch_url(f"http://{host}:{server.server_port}/")
    assert server.hits == []


async def test_ipv6_loopback_blocked():
    with pytest.raises(BlockedAddressError):
        await scraper.fetch_url("http://[::1]:9/")


async def test_redirect_to_private_address_blocked(server, fake_dns):
    fake_dns["public.test"] = ["127.0.0.1"]
    fake_dns["internal.test"] = ["10.0.0.5"]
    server.routes["/go"] = (302, {"Location": "http://internal.test/admin"}, b"")

    with pytest.raises(BlockedAddressError):
        await scraper.fetch_url(f"http://public.test:{server.server_port}/go")
    assert server.hits == ["/go"]


async def test_mixed_public_and_private_answers_blocked(server, fake_dns):
    fake_dns["mixed.test"] = ["127.0.0.1", "10.0.0.5"]
    with pytest.raises(BlockedAddressError):
        await scraper.fetch_url(f"http://mixed.test:{server.server_port}/")
    assert server.hits == []


async def test_connects_to_the_checked_address(server, fake_dns):
    # pinned.test exists only in fake_dns, so success means the checked address
    # was used directly, with no second lookup to rebind.
    fake_dns["pinned.test"] = ["127.0.0.1"]
    assert await scraper.fetch_url(f"http://pinned.test:{server.server_port}/") == "ok"
    assert fake_dns["lookups"] == ["pinned.test"]


async def test_falls_through_to_next_address(server, fake_dns, monkeypatch):
    monkeypatch.setattr(netguard, "is_public_address", lambda address: True)
    # Nothing listens on ::1 at this port, so the first address is refused.
    fake_dns["dual.test"] = ["::1", "127.0.0.1"]
    assert await scraper.fetch_url(f"http://dual.test:{server.server_port}/") == "ok"


async def test_opt_out_allows_loopback(server, monkeypatch):
    monkeypatch.setenv("ALLOW_PRIVATE_NETWORKS", "true")
    assert await scraper.fetch_url(f"http://127.0.0.1:{server.server_port}/") == "ok"


async def test_dns_failure_is_a_connect_error():
    with pytest.raises(httpx.ConnectError):
        await scraper.fetch_url("http://does-not-exist.invalid/")


async def test_oversized_body_rejected_after_decompression(server, monkeypatch):
    monkeypatch.setenv("ALLOW_PRIVATE_NETWORKS", "true")
    monkeypatch.setattr(scraper, "MAX_RESPONSE_BYTES", 1000)
    server.routes["/big"] = (200, {"Content-Encoding": "gzip"}, gzip.compress(b"x" * 5000))
    with pytest.raises(scraper.ResponseTooLargeError):
        await scraper.fetch_url(f"http://127.0.0.1:{server.server_port}/big")


async def test_charset_from_header_is_kept(server, monkeypatch):
    monkeypatch.setenv("ALLOW_PRIVATE_NETWORKS", "true")
    headers = {"Content-Type": "text/html; charset=iso-8859-1"}
    server.routes["/latin"] = (200, headers, "caf\u00e9".encode("latin-1"))
    url = f"http://127.0.0.1:{server.server_port}/latin"
    assert await scraper.fetch_url(url) == "caf\u00e9"
