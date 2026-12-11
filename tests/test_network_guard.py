import ipaddress
import socket
from collections.abc import Iterable

import httpcore
import httpx
import pytest

from tech_edge.processing.errors import BlockedDestinationError, DnsNotFoundError
from tech_edge.processing.network_guard import (
    DestinationPolicy,
    GuardedNetworkBackend,
    GuardedTransport,
    is_public_address,
)

pytestmark = pytest.mark.anyio

PUBLIC_V4 = "93.184.215.14"
PUBLIC_V6 = "2606:2800:21f:cb07:6820:80da:af6b:8b2c"


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",  # loopback
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",  # private
        "169.254.169.254",  # AWS / Azure / GCP metadata (link-local)
        "100.100.100.200",  # Alibaba Cloud metadata (carrier-grade NAT)
        "192.0.0.192",  # Oracle Cloud metadata
        "0.0.0.0",
        "255.255.255.255",
        "224.0.0.1",  # multicast
        "240.0.0.1",  # reserved
        "198.18.0.1",  # benchmarking
        "::1",
        "::",
        "fe80::1",  # link-local
        "fd00:ec2::254",  # AWS metadata over IPv6 (unique local)
        "::ffff:127.0.0.1",  # IPv4-mapped
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
        "2002:7f00:1::",  # 6to4 of 127.0.0.1
        "ff02::1",  # multicast
    ],
)
def test_internal_addresses_are_not_public(address: str) -> None:
    assert not is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", [PUBLIC_V4, "8.8.8.8", "1.1.1.1", PUBLIC_V6, "2606:4700::1111"])
def test_internet_addresses_are_public(address: str) -> None:
    assert is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://LOCALHOST./",
        "http://app.localhost/",
        "http://printer.local/",
        "http://db.internal/",
        "http://metadata.google.internal/",
        "http://router.home.arpa/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/",
        "https://example.com:22/",
        "ftp://example.com/",
    ],
)
def test_policy_rejects_internal_urls(url: str) -> None:
    with pytest.raises(BlockedDestinationError):
        DestinationPolicy().check_url(url)


@pytest.mark.parametrize(
    "url", ["https://example.com/a", "http://example.com:80/", f"https://{PUBLIC_V4}/"]
)
def test_policy_accepts_public_urls(url: str) -> None:
    DestinationPolicy().check_url(url)


def test_allowed_ports_are_configurable() -> None:
    DestinationPolicy(frozenset({443, 8443})).check_url("https://example.com:8443/")
    with pytest.raises(BlockedDestinationError):
        DestinationPolicy(frozenset({443})).check_url("http://example.com/")


# --- connection-time checks ------------------------------------------------------


class FakeStream(httpcore.AsyncNetworkStream):
    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
        return None

    async def aclose(self) -> None:
        return None


class RecordingBackend(httpcore.AsyncNetworkBackend):
    """Stands in for real sockets: records where connections went."""

    def __init__(self, refuse: Iterable[str] = ()) -> None:
        self.connected: list[tuple[str, int]] = []
        self.refuse = set(refuse)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected.append((host, port))
        if host in self.refuse:
            raise httpcore.ConnectError("refused")
        return FakeStream()


class FakeDns:
    """Answers lookups from a script; each lookup takes the next answer for that name."""

    def __init__(self, answers: dict[str, list[list[str] | Exception]]) -> None:
        self.answers = answers
        self.lookups: list[str] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        answer = self.answers[host].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def guarded(dns: FakeDns, inner: RecordingBackend) -> GuardedNetworkBackend:
    return GuardedNetworkBackend(DestinationPolicy(), resolver=dns, inner=inner)


async def test_connects_to_the_address_it_checked() -> None:
    dns = FakeDns({"news.example": [[PUBLIC_V4]]})
    inner = RecordingBackend()
    await guarded(dns, inner).connect_tcp("news.example", 443, timeout=5)
    # The socket goes to the checked IP, never the name, so the name cannot be
    # resolved a second time to somewhere else (DNS rebinding).
    assert inner.connected == [(PUBLIC_V4, 443)]
    assert dns.lookups == ["news.example"]


async def test_dns_rebinding_is_caught_on_the_next_connection() -> None:
    dns = FakeDns({"rebind.example": [[PUBLIC_V4], ["127.0.0.1"]]})
    inner = RecordingBackend()
    backend = guarded(dns, inner)
    await backend.connect_tcp("rebind.example", 80, timeout=5)
    with pytest.raises(BlockedDestinationError):
        await backend.connect_tcp("rebind.example", 80, timeout=5)
    assert inner.connected == [(PUBLIC_V4, 80)]


@pytest.mark.parametrize(
    "answer",
    [["10.0.0.7"], ["169.254.169.254"], [PUBLIC_V4, "127.0.0.1"], ["::ffff:192.168.0.1"]],
)
async def test_names_resolving_to_internal_addresses_are_blocked(answer: list[str]) -> None:
    inner = RecordingBackend()
    with pytest.raises(BlockedDestinationError):
        await guarded(FakeDns({"evil.example": [answer]}), inner).connect_tcp(
            "evil.example", 80, timeout=5
        )
    assert inner.connected == []


async def test_disguised_ip_hosts_are_checked_by_address() -> None:
    # 2130706433 is 127.0.0.1 written as one number; resolvers accept it.
    inner = RecordingBackend()
    with pytest.raises(BlockedDestinationError):
        await guarded(FakeDns({"2130706433": [["127.0.0.1"]]}), inner).connect_tcp(
            "2130706433", 80, timeout=5
        )
    assert inner.connected == []


async def test_tries_each_checked_address_in_turn() -> None:
    dns = FakeDns({"news.example": [[PUBLIC_V6, PUBLIC_V4]]})
    inner = RecordingBackend(refuse={PUBLIC_V6})
    await guarded(dns, inner).connect_tcp("news.example", 443, timeout=5)
    assert inner.connected == [(PUBLIC_V6, 443), (PUBLIC_V4, 443)]


async def test_unknown_host_is_permanent() -> None:
    error = socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")
    with pytest.raises(DnsNotFoundError) as info:
        await guarded(FakeDns({"nope.example": [error]}), RecordingBackend()).connect_tcp(
            "nope.example", 80, timeout=5
        )
    assert not info.value.retryable


async def test_temporary_dns_failure_is_a_connect_error() -> None:
    error = socket.gaierror(socket.EAI_AGAIN, "temporary failure")
    with pytest.raises(httpcore.ConnectError):  # httpx turns this into a retryable error
        await guarded(FakeDns({"flaky.example": [error]}), RecordingBackend()).connect_tcp(
            "flaky.example", 80, timeout=5
        )


async def test_unix_sockets_are_refused() -> None:
    with pytest.raises(BlockedDestinationError):
        await guarded(FakeDns({}), RecordingBackend()).connect_unix_socket("/var/run/docker.sock")


async def test_httpx_requests_go_through_the_guard() -> None:
    # Fails if an httpx upgrade stops GuardedTransport from using its backend.
    dns = FakeDns({"news.example": [[PUBLIC_V4]], "evil.example": [["10.0.0.1"]]})
    inner = RecordingBackend(refuse={PUBLIC_V4})
    transport = GuardedTransport(
        DestinationPolicy(), limits=httpx.Limits(), resolver=dns, inner_backend=inner
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://news.example/")
        with pytest.raises(BlockedDestinationError):
            await client.get("http://evil.example/")
    assert inner.connected == [(PUBLIC_V4, 80)]
