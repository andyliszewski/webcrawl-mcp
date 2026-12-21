"""Connection guard that keeps fetches on the public internet.

URLs reach this server from a model and from the pages it reads, so neither is
trusted to choose a destination on the local machine or network (SSRF).

The check runs where the TCP connection is opened, not on the URL string. That
covers every redirect hop and odd address spellings, and because the connection
goes to the address that was checked, a second DNS answer cannot replace it.
"""

import asyncio
import ipaddress
import os
import socket
import time

import httpcore
import httpx

# Ceiling for one address when others remain, so a dead route (often IPv6)
# doesn't use up the whole connect timeout.
_ATTEMPT_TIMEOUT = 5.0

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


class BlockedAddressError(httpx.RequestError):
    """Raised when a host resolves to an address that is not public."""


def allow_private_networks() -> bool:
    """Read ALLOW_PRIVATE_NETWORKS env flag (default false)."""
    return os.environ.get("ALLOW_PRIVATE_NETWORKS", "false").lower() == "true"


def is_public_address(address: str) -> bool:
    """True if address is a public unicast IP.

    IPv6 forms that carry an IPv4 address are judged by the IPv4 address.
    """
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_public_address(str(embedded))
        if ip.is_site_local or ip in _IPV4_COMPATIBLE:
            return False
    return ip.is_global and not ip.is_multicast


async def resolve(host: str, port: int) -> list[str]:
    """Resolve host to unique IP addresses, in the system's preferred order."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return list(dict.fromkeys(info[4][0] for info in infos))


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Resolves, checks, then connects to the checked address."""

    def __init__(self) -> None:
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            async with asyncio.timeout(timeout):
                addresses = await resolve(host, port)
        except TimeoutError as err:
            raise httpcore.ConnectTimeout(f"DNS lookup timed out for {host}") from err
        except (OSError, UnicodeError) as err:
            raise httpcore.ConnectError(f"DNS lookup failed for {host}: {err}") from err

        if not addresses:
            raise httpcore.ConnectError(f"no addresses for {host}")

        # One private answer is enough to refuse: a public site has no reason
        # to publish one, and skipping it would hide a rebinding attempt.
        if not all(is_public_address(address) for address in addresses):
            raise BlockedAddressError(
                f"blocked: {host} resolves to a private or reserved address. "
                f"Set ALLOW_PRIVATE_NETWORKS=true to allow local fetches."
            )

        for index, address in enumerate(addresses):
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            is_last = index == len(addresses) - 1
            if not is_last:
                remaining = (
                    _ATTEMPT_TIMEOUT
                    if remaining is None
                    else min(remaining, _ATTEMPT_TIMEOUT)
                )
            try:
                return await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if is_last:
                    raise

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx transport whose connections all go through _GuardedBackend."""

    def __init__(self) -> None:
        super().__init__()
        # httpx has no public option for the network backend; httpcore does.
        # pyproject.toml caps httpx because this relies on the _pool attribute.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_GuardedBackend(),
        )


def build_transport() -> httpx.AsyncBaseTransport | None:
    """Transport for page fetches; None (httpx default) when opted out."""
    return None if allow_private_networks() else GuardedTransport()
