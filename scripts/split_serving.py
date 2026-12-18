"""Local eligibility calculations for a captured route result, without a live gateway."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from genealogy.model import canonical_bytes


@dataclass(frozen=True)
class RouteResult:
    generation: str
    audience: Literal["public", "family"]
    # Digest of the exact request variant, response bytes and complete dependency set.
    result: str
    items: frozenset[str]
    eligible_without_authority: bool = False


@dataclass(frozen=True)
class Policy:
    generation: str
    epoch: int
    # Deadlines and restrictions are computed privately for the active generation.
    denied: frozenset[str]
    deadlines: tuple[tuple[str, int], ...]
    processed_head: bool = True


@dataclass(frozen=True)
class PublicSnapshot:
    generation: str
    result: str
    epoch: int
    issued: int
    expires: int
    policy_deadline: int

    def message(self) -> bytes:
        return b"genealogy/public-route/v1\0" + canonical_bytes(asdict(self))


def eligible(
    route: RouteResult,
    *,
    current: Policy | None,
    now: int | None,
    approved_family: bool,
    known_epoch: int,
    baseline: bool = False,
    gateway_covers_all: bool = False,
    independent_handler: bool = False,
    audience_items: frozenset[str] = frozenset(),
    maximum_age: int | None = None,
    snapshot: PublicSnapshot | None = None,
    signature: bytes = b"",
    key: Ed25519PublicKey | None = None,
) -> bool:
    """The caller supplies verified complete result dependencies, never a URL prefix."""
    if now is None or (baseline and not gateway_covers_all):
        return False
    if route.audience == "family" and not approved_family:
        return False
    if current is not None:
        if (
            route.generation != current.generation
            or not current.processed_head
            or current.epoch < known_epoch
        ):
            return False
        # Only the gateway can attest both the exact handler and its signed
        # declaration. An empty measured result alone is never this proof.
        if independent_handler and gateway_covers_all and not baseline and not route.items:
            return True
        # Exact native lists are usable only inside a complete generation inventory.
        if gateway_covers_all and (
            not route.items <= audience_items
            or not current.denied <= audience_items
            or any(now >= until and item not in audience_items for item, until in current.deadlines)
        ):
            return False
        scope = audience_items if baseline else route.items
        return not (scope & current.denied) and all(
            now < deadline for item, deadline in current.deadlines if item in scope
        )
    if (
        route.audience != "public"
        or not route.eligible_without_authority
        or snapshot is None
        or key is None
        or maximum_age is None
        or maximum_age <= 0
    ):
        return False
    try:
        key.verify(signature, snapshot.message())
    except InvalidSignature:
        return False
    return (snapshot.generation, snapshot.result, snapshot.epoch) == (
        route.generation,
        route.result,
        known_epoch,
    ) and snapshot.issued <= now < min(
        snapshot.issued + maximum_age, snapshot.expires, snapshot.policy_deadline
    )
