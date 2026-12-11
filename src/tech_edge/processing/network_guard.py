"""Protection against server-side request forgery (SSRF).

Clients choose the URLs this service fetches, so without checks they could make it
request internal services: localhost, private networks, or a cloud provider's
metadata endpoint (which can hand out credentials). Checks happen at two layers:

1. URL checks (``DestinationPolicy.check_url``): scheme, port and host name, applied
   when a batch is submitted and again to every redirect target before following it.
2. Connection checks (``GuardedNetworkBackend``): every new connection resolves the
   host itself, rejects it if any resolved address is not public, and connects to the
   exact address it checked. A host name that resolves differently on a second lookup
   (DNS rebinding), or a disguised address such as ``http://2130706433/`` (127.0.0.1),
   cannot slip past, because there is no second lookup.

TLS still verifies the certificate against the original host name.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

import httpcore
import httpx

from tech_edge.processing.errors import BlockedDestinationError, DnsNotFoundError

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type Resolver = Callable[[str, int], Awaitable[list[str]]]

DEFAULT_PORTS = {"http": 80, "https": 443}

# Names that only mean something inside a network, plus well-known metadata hosts.
# Their addresses would be caught at connection time anyway; rejecting the names
# gives a clear error at submission.
BLOCKED_HOSTNAMES = frozenset(
    {"localhost", "metadata", "metadata.google.internal", "instance-data", "kubernetes"}
)
BLOCKED_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".home.arpa")

# IPv6 prefix that translates to IPv4 (RFC 6052). Python counts it as global even when
# the embedded IPv4 address is, say, 127.0.0.1.
NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def _embedded_ipv4(address: IPAddress) -> list[ipaddress.IPv4Address]:
    """IPv4 addresses that an IPv6 address carries and may be routed to."""
    if not isinstance(address, ipaddress.IPv6Address):
        return []
    embedded = [address.ipv4_mapped, address.sixtofour]
    if address.teredo:
        embedded.extend(address.teredo)
    if address in NAT64_PREFIX:
        embedded.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return [ip for ip in embedded if ip is not None]


def is_public_address(address: IPAddress) -> bool:
    """True only for globally routable unicast addresses.

    Rejects loopback, private, link-local (including 169.254.169.254, the AWS, Azure
    and GCP metadata address), carrier-grade NAT (including Alibaba's 100.100.100.200
    metadata address), unique-local IPv6 (including AWS's fd00:ec2::254), multicast,
    reserved and documentation ranges, and IPv6 forms that embed any of those.
    """
    for candidate in (address, *_embedded_ipv4(address)):
        if (
            not candidate.is_global
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_private
        ):
            return False
    return True


def _parse_address(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class DestinationPolicy:
    allowed_ports: frozenset[int] = field(default_factory=lambda: frozenset({80, 443}))

    def check_url(self, url: str | httpx.URL) -> None:
        """Reject a disallowed scheme, port or host. Raises BlockedDestinationError."""
        parsed = httpx.URL(url) if isinstance(url, str) else url
        if parsed.scheme not in DEFAULT_PORTS:
            raise BlockedDestinationError(f"scheme {parsed.scheme!r} is not allowed")
        if not parsed.host:
            raise BlockedDestinationError("URL has no host")
        self.check_port(parsed.port or DEFAULT_PORTS[parsed.scheme])
        self.check_host(parsed.host)

    def check_port(self, port: int) -> None:
        if port not in self.allowed_ports:
            allowed = ", ".join(str(p) for p in sorted(self.allowed_ports))
            raise BlockedDestinationError(f"port {port} is not allowed (allowed: {allowed})")

    def check_host(self, host: str) -> None:
        """Reject internal host names and non-public IP literals."""
        address = _parse_address(host)
        if address is not None:
            self.check_address(address, host)
            return
        name = host.rstrip(".").lower()
        if name in BLOCKED_HOSTNAMES or name.endswith(BLOCKED_SUFFIXES):
            raise BlockedDestinationError(f"host {host!r} is internal")

    def check_address(self, address: IPAddress, host: str) -> None:
        if is_public_address(address):
            return
        if _parse_address(host) == address:
            raise BlockedDestinationError(f"{address} is not a public address")
        raise BlockedDestinationError(f"{host} resolves to non-public address {address}")


async def system_resolve(host: str, port: int) -> list[str]:
    """Every address the operating system's resolver returns for host, in its order."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


# Resolver errors meaning "this name does not exist", as opposed to "try again".
NOT_FOUND_ERRNOS = frozenset(
    code for code in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None)) if code is not None
)


class GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolves, checks and connects in one step, so the checked address is the one used."""

    def __init__(
        self,
        policy: DestinationPolicy,
        *,
        resolver: Resolver = system_resolve,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._policy = policy
        self._resolve = resolver
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore's interface
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self._policy.check_port(port)
        self._policy.check_host(host)
        addresses = await self._lookup(host, port, timeout)
        for address in addresses:
            # All or nothing: a name with one public and one private address is refused,
            # rather than hoping the public one gets used.
            parsed = _parse_address(address)
            if parsed is None:
                raise BlockedDestinationError(f"{host} resolved to unparseable {address!r}")
            self._policy.check_address(parsed, host)

        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        assert last_error is not None  # _lookup never returns an empty list
        raise last_error

    async def _lookup(self, host: str, port: int, limit: float | None) -> list[str]:
        try:
            async with asyncio.timeout(limit):
                addresses = await self._resolve(host, port)
        except TimeoutError:
            raise httpcore.ConnectTimeout(f"DNS lookup for {host} timed out") from None
        except socket.gaierror as exc:
            if exc.errno in NOT_FOUND_ERRNOS:
                raise DnsNotFoundError(f"{host} does not exist (DNS)") from exc
            raise httpcore.ConnectError(f"DNS lookup for {host} failed: {exc}") from exc
        if not addresses:
            raise DnsNotFoundError(f"{host} has no addresses (DNS)")
        return addresses

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore's interface
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedDestinationError("Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx transport whose connections all go through GuardedNetworkBackend.

    Environment proxy settings are ignored: through a proxy, the proxy would choose
    the destination address and the checks above would be bypassed.
    """

    def __init__(
        self,
        policy: DestinationPolicy,
        *,
        limits: httpx.Limits,
        resolver: Resolver = system_resolve,
        inner_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        super().__init__(limits=limits, trust_env=False)
        # httpx has no public option for the network backend, so replace the pool it
        # built with one configured the same way plus our backend. tests/test_network_guard.py
        # fails if an httpx upgrade stops routing connections through it.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=GuardedNetworkBackend(policy, resolver=resolver, inner=inner_backend),
        )
