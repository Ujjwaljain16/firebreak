"""The traffic plan: when each request starts and what it does.

Arrival times and actions depend only on the seed, never on responses, so the same seed replays
the same request sequence. That keeps scenario runs comparable across commits.
"""

import heapq
import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

type Action = Literal["add_item", "view_cart", "checkout", "recommendations"]

CATALOG: tuple[tuple[str, int], ...] = (
    ("SKU-1001", 1299),
    ("SKU-1002", 2499),
    ("SKU-1003", 599),
    ("SKU-1004", 8999),
    ("SKU-1005", 349),
)
MIX: dict[Action, float] = {"add_item": 0.5, "view_cart": 0.25, "checkout": 0.25}
MAX_OPEN_CARTS = 50
LEGACY_CARTS = 500  # cart ids the outdated app still remembers
# Above the checkout share of the mix, so carts accumulate up to the cap instead of running dry
# (an empty pool forces add_item and would skew the mix).
NEW_CART_P = 0.6


@dataclass(frozen=True)
class PlannedRequest:
    at_s: float
    action: Action
    cart_id: str
    sku: str | None = None
    quantity: int | None = None
    unit_price_cents: int | None = None
    user_agent: str | None = None  # set only on an attacker's requests


@dataclass(frozen=True)
class Attacker:
    """Someone who views a cart whose id is their message, with a user agent of their own."""

    rps: float
    cart_id: str
    user_agent: str


def plan(
    rps: float,
    seed: int,
    duration_s: float | None = None,
    legacy_rps: float = 0.0,
    attacker: Attacker | None = None,
) -> Iterator[PlannedRequest]:
    """Poisson arrivals at `rps`, each a step in some shopper's cart journey.

    `legacy_rps` adds an outdated app that still asks for cart recommendations, a feature that
    has been retired. It has its own random stream, so shopper traffic for a seed is the same
    with or without it.
    """
    streams = [_shoppers(rps, seed, duration_s)]
    if legacy_rps > 0:
        streams.append(_legacy_app(legacy_rps, seed, duration_s))
    if attacker is not None:
        streams.append(_attacker(attacker, seed, duration_s))
    return streams[0] if len(streams) == 1 else heapq.merge(*streams, key=lambda r: r.at_s)


def _legacy_app(rps: float, seed: int, duration_s: float | None) -> Iterator[PlannedRequest]:
    rng = random.Random(f"legacy-{seed}")  # noqa: S311 - traffic simulation, not security
    t = 0.0
    while True:
        t += rng.expovariate(rps)
        if duration_s is not None and t >= duration_s:
            return
        yield PlannedRequest(t, "recommendations", f"app-{rng.randrange(LEGACY_CARTS)}")


def _attacker(who: Attacker, seed: int, duration_s: float | None) -> Iterator[PlannedRequest]:
    rng = random.Random(f"attacker-{seed}")  # noqa: S311 - traffic simulation, not security
    t = 0.0
    while True:
        t += rng.expovariate(who.rps)
        if duration_s is not None and t >= duration_s:
            return
        yield PlannedRequest(t, "view_cart", who.cart_id, user_agent=who.user_agent)


def _shoppers(rps: float, seed: int, duration_s: float | None) -> Iterator[PlannedRequest]:
    if rps <= 0:
        raise ValueError("rps must be positive")
    rng = random.Random(seed)  # noqa: S311 - traffic simulation, not security
    actions = list(MIX)
    weights = list(MIX.values())
    open_carts: list[str] = []
    carts_created = 0
    t = 0.0
    while True:
        t += rng.expovariate(rps)
        if duration_s is not None and t >= duration_s:
            return
        action = rng.choices(actions, weights)[0] if open_carts else "add_item"

        if action == "add_item":
            room = len(open_carts) < MAX_OPEN_CARTS
            if not open_carts or (room and rng.random() < NEW_CART_P):
                cart_id = f"lg{seed}-{carts_created}"
                carts_created += 1
                open_carts.append(cart_id)
            else:
                cart_id = rng.choice(open_carts)
            sku, price = rng.choice(CATALOG)
            yield PlannedRequest(t, "add_item", cart_id, sku, rng.randint(1, 3), price)
        elif action == "view_cart":
            yield PlannedRequest(t, "view_cart", rng.choice(open_carts))
        else:
            yield PlannedRequest(t, "checkout", open_carts.pop(rng.randrange(len(open_carts))))
