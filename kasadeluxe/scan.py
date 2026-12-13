"""Find TPAP plugs on the local network. Sends only the password-free discovery request."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx

from .transport import normalize_mac

MAX_HOSTS = 1024  # a /22
PARALLEL = 64


def default_subnet() -> str:
    """The /24 around this machine's main address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # UDP connect sends nothing; it only picks a route
            ip = s.getsockname()[0]
        except OSError:
            ip = "127.0.0.1"
    return str(ipaddress.ip_network(f"{ip}/24", strict=False))


def parse_subnet(subnet: str) -> ipaddress.IPv4Network:
    net = ipaddress.ip_network(subnet.strip(), strict=False)
    if net.version != 4 or not net.is_private:
        raise ValueError("only private IPv4 networks can be scanned")
    if net.num_addresses > MAX_HOSTS:
        raise ValueError(f"network too large: use /{32 - MAX_HOSTS.bit_length() + 1} or smaller")
    return net


async def scan(subnet: str, port: int = 80) -> list[dict]:
    net = parse_subnet(subnet)
    gate = asyncio.Semaphore(PARALLEL)
    body = {"method": "login", "params": {"sub_method": "discover"}}

    async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.5), headers={"Connection": "close"},
                                 limits=httpx.Limits(max_connections=PARALLEL), trust_env=False) as client:  # fmt: skip

        async def probe(host: str) -> dict | None:
            async with gate:
                try:
                    result = (await client.post(f"http://{host}:{port}/", json=body)).json()["result"]
                    if not isinstance(result["tpap"], dict):
                        return None
                    return {"host": host, "port": port, "mac": normalize_mac(result.get("mac"))}
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    return None

        found = await asyncio.gather(*(probe(str(h)) for h in net.hosts()))
    return [f for f in found if f]
