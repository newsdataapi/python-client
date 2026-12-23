"""Real-time news streaming example for the newsdataapi SDK.

Run with::

    NEWSDATA_API_KEY=<key> python examples/websocket_usage.py

Set NEWSDATA_WS_MODE=async to run the asyncio example instead of the sync one.

Articles are matched by a registered query. If NEWSDATA_REGISTRATION_ID is
set, that query is streamed directly; otherwise the example registers a demo
query first and prints the resulting ``registration_id`` so you can reuse it
on the next run or remove it later with
``NewsDataApiWebSocket(client).websocket_delete(registration_id)``. The demo
query is a news query (``q="pizza"``); set NEWSDATA_WS_TYPE=market for a
financial-market query instead (``market_id=["aapl-us-vy", "msft-us-vy"]``,
which needs market access on your plan). Market articles also carry the
``ticker`` and ``market_id`` they mention.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from newsdataapi import (
    NewsDataApiClient,
    NewsdataAPIError,
    NewsDataApiWebSocket,
    NewsdataWebSocketAuthError,
)

DEMO_MARKET_IDS = ["aapl-us-vy", "msft-us-vy"]  # Apple and Microsoft listings


def _client_and_registration() -> tuple[NewsDataApiClient, str]:
    apikey = os.environ.get("NEWSDATA_API_KEY")
    if not apikey:
        raise SystemExit(
            "Set NEWSDATA_API_KEY in your environment before running this example."
        )
    client = NewsDataApiClient(apikey)
    registration_id = os.environ.get("NEWSDATA_REGISTRATION_ID")
    if not registration_id:
        registration_id = _register_demo_query(client)
    return client, registration_id


def _register_demo_query(client: NewsDataApiClient) -> str:
    """Register a demo query and return its ``registration_id``: a market
    query when NEWSDATA_WS_TYPE=market, otherwise a news query.

    Registering an identical query again answers HTTP 409 with the existing
    id in the response body — reuse it instead of failing.
    """
    ws = NewsDataApiWebSocket(client)
    try:
        if os.environ.get("NEWSDATA_WS_TYPE") == "market":
            query = f"market_id={','.join(DEMO_MARKET_IDS)}"
            response = ws.websocket_register_market(market_id=DEMO_MARKET_IDS)
        else:
            query = 'q="pizza"'
            response = ws.websocket_register_news(q="pizza")
    except NewsdataAPIError as exc:
        if exc.status_code == 409 and exc.response_body:
            registration_id: str = exc.response_body["results"]["registration_id"]
            print(f"query already registered; reusing {registration_id}")
            return registration_id
        raise
    registration_id = response["results"]["registration_id"]
    print(f"registered demo query {query} -> {registration_id}")
    return registration_id


def _print_article(article: dict[str, Any]) -> None:
    # market articles also list the tickers they mention
    tickers = article.get("ticker")
    prefix = f"[{', '.join(tickers)}] " if isinstance(tickers, list) and tickers else ""
    print(f"{prefix}{article.get('title')} - {article.get('url')}")


def sync_example() -> None:
    client, registration_id = _client_and_registration()

    # Iterate to receive matched news as it is published. Transient drops are
    # reconnected automatically; press Ctrl+C to stop. The context manager is
    # optional — it just closes the socket promptly when the block exits.
    with NewsDataApiWebSocket(client) as ws:
        for response in ws.stream(registration_id):
            for article in response["results"]:
                _print_article(article)


async def async_example() -> None:
    client, registration_id = _client_and_registration()

    # The async counterpart — same behavior, awaited iteration.
    async with NewsDataApiWebSocket(client) as ws:
        async for response in ws.stream_async(registration_id):
            for article in response["results"]:
                _print_article(article)


def main() -> None:
    try:
        if os.environ.get("NEWSDATA_WS_MODE") == "async":
            asyncio.run(async_example())
        else:
            sync_example()
    except NewsdataWebSocketAuthError as exc:
        # Permanent rejection: bad key, no WebSocket entitlement (or no
        # market access, for a market query), unknown registration_id,
        # device limit, or exhausted quota.
        print(f"connection rejected: {exc}")
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
