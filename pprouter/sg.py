"""Client side of the Singapore inference gateway (sg-gateway), reached over the CCN link.

The link is private, and the gateway still accepts only clients presenting a certificate
from our CA; this side pins that CA and presents its own certificate. A poller reads the
gateway's /health so routing can skip a pool before a request waits on it.

/health contract (sg-gateway): {"pools": {"<served model name>": {"healthy": bool,
"queue": int, "running": int, "kv_cache": float}}}
"""

import asyncio
import logging
import ssl
import time

import httpx

log = logging.getLogger(__name__)

# Consecutive failed health polls after which every sg pool counts as unavailable.
FAILURES_BEFORE_DOWN = 3


def mtls_client(settings) -> httpx.AsyncClient:
    context = ssl.create_default_context(cafile=settings.sg_ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(settings.sg_client_cert, settings.sg_client_key)
    return httpx.AsyncClient(
        verify=context,
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=64, keepalive_expiry=60),
        timeout=httpx.Timeout(settings.timeout_seconds, connect=5),
    )


def health_url(api_base: str) -> str:
    base = api_base.rstrip("/")
    return (base[: -len("/v1")] if base.endswith("/v1") else base) + "/health"


class SgHealth:
    def __init__(self, client: httpx.AsyncClient, api_base: str, interval: float, max_queue: int):
        self.client, self.url = client, health_url(api_base)
        self.interval, self.max_queue = interval, max_queue
        self.pools: dict[str, dict] | None = None  # None until the first successful poll
        self.failures = 0
        self.checked_at = 0.0
        self.task: asyncio.Task | None = None

    def available(self, model_id: str) -> bool:
        if self.failures >= FAILURES_BEFORE_DOWN:
            return False
        if self.pools is None:
            return True  # not polled yet; the request itself will find out
        pool = self.pools.get(model_id)
        try:
            return bool(
                isinstance(pool, dict)
                and pool.get("healthy") is True
                and int(pool.get("queue", 0)) <= self.max_queue
            )
        except (TypeError, ValueError):
            return False  # malformed report: treat the pool as unavailable

    async def poll(self):
        try:
            response = await self.client.get(self.url, timeout=self.interval)
            response.raise_for_status()
            pools = response.json()["pools"]
            if not isinstance(pools, dict):
                raise ValueError("pools must be an object")
            self.pools, self.failures = pools, 0
        except Exception as exc:  # noqa: BLE001 - any failure counts against health
            self.failures += 1
            if self.failures == FAILURES_BEFORE_DOWN:
                log.warning("sg-gateway health failing; routing around Singapore: %s", type(exc).__name__)
        self.checked_at = time.time()

    async def run(self):
        while True:
            await self.poll()
            await asyncio.sleep(self.interval)

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
