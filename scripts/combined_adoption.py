"""Authenticated combined-predecessor adoption and host split-authority helpers.

Enables the normal host dispatcher to adopt a running combined installation into
split primary/recovery serving without requiring an existing split installation
pointer or stage inventory, while preserving legacy journals and enforcing
current withdrawal authority under policy.lock.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from asset_transfer import sync_directory
from combined_preflight import (
    COMBINED_STOPPED,
    DENIAL_HISTORY,
    MAX_INPUT_BYTES,
    PUBLICATION_PENDING,
    SPLIT_INSTALLATION,
    SPLIT_ONLY,
    SPLIT_PENDING,
    SPLIT_RECEIPT,
    PolicyPending,
    active_restrictions,
    check_authority_dir,
    check_grants,
    read_private_json,
    strict_json,
)
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from operation_files import (
    Stop,
    atomic,
    locked,
    no_links,
    private_dir,
    private_read,
    read_json,
    write_json,
)
from withdrawal_alerts import queue_alert, retry_alerts

from genealogy.model import canonical_bytes

ADOPTION_DOMAIN = b"genealogy/combined-adoption/v1\0"
POLICY_DOMAIN = b"genealogy/split-policy/v1\0"
AUDIENCES = ("public", "family")

DRAIN_SECONDS = 10


class PolicySuperseded(Stop):
    """Current host policy authority supersedes the candidate adoption plan."""


@dataclass(frozen=True)
class AdoptionTrust:
    installation: str
    adoption_key: str
    policy_key: str
    owner_key: str | None = None


@dataclass(frozen=True)
class TargetRelease:
    commit: str
    generation: str


@dataclass(frozen=True)
class AdoptionPlan:
    installation: str
    predecessor: dict[str, Any]
    backup_sha256: str
    primary: TargetRelease
    recovery: TargetRelease
    data_commit: str
    policy_epoch: int
    policy: str
    policy_deadline: int
    proof: str
    adoption_sha256: str
    policy_envelope: bytes

    @property
    def predecessor_commit(self) -> str:
        return str(self.predecessor["previous"]["commit"])


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hex(value: Any, length: int, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
        raise Stop(f"Invalid {label}")
    return value


def _nonempty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise Stop(f"Invalid {label}")
    return value


def _strict_int(value: Any, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise Stop(f"Invalid {label}")
    return value


def _verify_ed25519(public_hex: str, signature_hex: str, message: bytes, label: str) -> None:
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_hex))
        key.verify(bytes.fromhex(signature_hex), message)
    except (ValueError, InvalidSignature):
        raise Stop(f"Invalid {label} signature") from None


def load_trust(path: Path) -> AdoptionTrust:
    doc = read_private_json(path)
    allowed = {"installation", "adoption_key", "policy_key", "owner_key"}
    if not {"installation", "adoption_key", "policy_key"} <= set(doc) or not set(doc) <= allowed:
        raise Stop("Invalid adoption trust fields")
    installation = _nonempty_str(doc["installation"], "installation")
    adoption_key = _hex(doc["adoption_key"], 64, "adoption_key")
    policy_key = _hex(doc["policy_key"], 64, "policy_key")
    owner_key = _hex(doc["owner_key"], 64, "owner_key") if "owner_key" in doc else None
    keys = [bytes.fromhex(adoption_key), bytes.fromhex(policy_key)]
    if owner_key is not None:
        keys.append(bytes.fromhex(owner_key))
    if len(set(keys)) != len(keys):
        raise Stop("Adoption, policy and owner keys must be distinct")
    return AdoptionTrust(
        installation=installation,
        adoption_key=adoption_key,
        policy_key=policy_key,
        owner_key=owner_key,
    )


def _validate_grants(grants: Any) -> None:
    if not isinstance(grants, dict) or set(grants) != set(AUDIENCES):
        raise Stop("Invalid policy audience grants")
    for audience in AUDIENCES:
        row = grants[audience]
        if not isinstance(row, dict) or set(row) != {"denied", "deadlines"}:
            raise Stop("Invalid policy audience row")
        denied = row["denied"]
        if (
            not isinstance(denied, list)
            or not all(isinstance(item, str) and item and item == item.strip() for item in denied)
            or denied != sorted(set(denied))
        ):
            raise Stop("Invalid policy denied list")
        deadlines = row["deadlines"]
        if not isinstance(deadlines, dict) or not all(
            isinstance(k, str) and k and type(v) is int for k, v in deadlines.items()
        ):
            raise Stop("Invalid policy deadlines")


def verify_policy_envelope(
    raw: bytes, policy_key_hex: str, *, now: int | None = None
) -> dict[str, Any]:
    if not raw or len(raw) > MAX_INPUT_BYTES:
        raise Stop("Policy envelope is empty or exceeds size limit")
    try:
        envelope = strict_json(raw)
    except ValueError:
        raise Stop("Invalid policy envelope JSON") from None
    if not isinstance(envelope, dict) or set(envelope) != {"state", "signature"}:
        raise Stop("Invalid policy envelope fields")
    state = envelope["state"]
    if not isinstance(state, dict):
        raise Stop("Invalid policy state")
    sig_hex = _hex(envelope["signature"], 128, "policy signature")
    _verify_ed25519(policy_key_hex, sig_hex, POLICY_DOMAIN + canonical_bytes(state), "policy")
    if raw != canonical_bytes({"state": state, "signature": sig_hex}):
        raise Stop("Policy envelope is not canonical")

    current_time = int(time.time()) if now is None else now
    _nonempty_str(state.get("installation"), "policy installation")
    _strict_int(state.get("sequence"), "policy sequence", minimum=1)
    _hex(state.get("previous"), 64, "policy previous")
    _hex(state.get("head"), 40, "policy head")
    if state.get("processed_head") is not True:
        raise Stop("Policy head is not processed")
    _strict_int(state.get("epoch"), "policy epoch", minimum=0)
    _hex(state.get("policy"), 64, "policy digest")
    deadline = _strict_int(state.get("deadline"), "policy deadline", minimum=1)
    if current_time >= deadline:
        raise Stop("Policy deadline has expired")
    _validate_grants(state.get("permissions"))
    generations = state.get("generations")
    if not isinstance(generations, dict) or not generations:
        raise Stop("Policy generations missing")
    for gen_id, grants in generations.items():
        _hex(gen_id, 64, "policy generation")
        _validate_grants(grants)
    targets = state.get("targets")
    if not isinstance(targets, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in targets.items()
    ):
        raise Stop("Invalid policy targets")
    proof = state.get("proof")
    if proof is not None:
        _hex(proof, 64, "policy proof")
    if not isinstance(state.get("clean"), dict):
        raise Stop("Invalid policy clean proofs")
    return state


def _validate_target(value: Any, label: str) -> TargetRelease:
    if not isinstance(value, dict) or set(value) != {"commit", "generation"}:
        raise Stop(f"Invalid {label} release target")
    return TargetRelease(
        commit=_hex(value["commit"], 40, f"{label} commit"),
        generation=_hex(value["generation"], 64, f"{label} generation"),
    )


def _validate_predecessor(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"previous", "previous_assets"}:
        raise Stop("Invalid combined predecessor statement")
    previous = value["previous"]
    if not isinstance(previous, dict) or set(previous) != {
        "commit",
        "corpus_commit",
        "generation",
        "rows",
    }:
        raise Stop("Invalid combined predecessor release")
    _hex(previous["commit"], 40, "predecessor commit")
    _hex(previous["corpus_commit"], 40, "predecessor corpus commit")
    _nonempty_str(previous["generation"], "predecessor generation")
    _strict_int(previous["rows"], "predecessor rows", minimum=0)
    assets = value["previous_assets"]
    if not isinstance(assets, dict) or not assets:
        raise Stop("Invalid combined predecessor assets")
    return value


def verify_adoption_plan(
    path: Path, trust: AdoptionTrust, *, now: int | None = None
) -> AdoptionPlan:
    doc = read_private_json(path)
    if set(doc) != {"statement", "signature", "policy_envelope"}:
        raise Stop("Invalid adoption plan fields")
    statement = doc["statement"]
    if not isinstance(statement, dict):
        raise Stop("Invalid adoption statement")
    sig_hex = _hex(doc["signature"], 128, "adoption signature")
    stmt_bytes = canonical_bytes(statement)
    _verify_ed25519(trust.adoption_key, sig_hex, ADOPTION_DOMAIN + stmt_bytes, "adoption")

    required_fields = {
        "version",
        "installation",
        "predecessor",
        "backup_sha256",
        "primary",
        "recovery",
        "data_commit",
        "policy_epoch",
        "policy",
        "policy_deadline",
        "proof",
    }
    if set(statement) != required_fields:
        raise Stop("Unexpected adoption statement fields")
    if _strict_int(statement["version"], "adoption version", minimum=1) != 1:
        raise Stop("Unsupported adoption statement version")
    installation = _nonempty_str(statement["installation"], "installation")
    if installation != trust.installation:
        raise Stop("Adoption installation does not match trust anchor")
    predecessor = _validate_predecessor(statement["predecessor"])
    backup_sha256 = _hex(statement["backup_sha256"], 64, "backup_sha256")
    primary = _validate_target(statement["primary"], "primary")
    recovery = _validate_target(statement["recovery"], "recovery")
    if primary.generation == recovery.generation:
        raise Stop("Primary and recovery generations must be distinct")
    data_commit = _hex(statement["data_commit"], 40, "data_commit")
    policy_epoch = _strict_int(statement["policy_epoch"], "policy_epoch", minimum=0)
    policy = _hex(statement["policy"], 64, "policy")
    policy_deadline = _strict_int(statement["policy_deadline"], "policy_deadline", minimum=1)
    proof = _hex(statement["proof"], 64, "proof")

    envelope_obj = doc["policy_envelope"]
    if not isinstance(envelope_obj, dict):
        raise Stop("Invalid adoption policy envelope")
    policy_raw = canonical_bytes(envelope_obj)
    policy_state = verify_policy_envelope(policy_raw, trust.policy_key, now=now)
    if (
        policy_state["installation"] != installation
        or policy_state["head"] != data_commit
        or policy_state["policy"] != policy
        or policy_state["epoch"] != policy_epoch
        or policy_state["deadline"] != policy_deadline
        or policy_state["proof"] != proof
        or policy_state["targets"]
        != {"primary": primary.generation, "recovery": recovery.generation}
        or primary.generation not in policy_state["generations"]
        or recovery.generation not in policy_state["generations"]
    ):
        raise Stop("Adoption policy envelope disagrees with signed statement")

    return AdoptionPlan(
        installation=installation,
        predecessor=predecessor,
        backup_sha256=backup_sha256,
        primary=primary,
        recovery=recovery,
        data_commit=data_commit,
        policy_epoch=policy_epoch,
        policy=policy,
        policy_deadline=policy_deadline,
        proof=proof,
        adoption_sha256=_sha256(stmt_bytes),
        policy_envelope=policy_raw,
    )


def write_serving_policy(
    root: Path,
    state: dict[str, Any],
    *,
    group: int | None = None,
    persist: Callable[[], None] | None = None,
) -> None:
    """Fence new readers, drain active readers, then publish policy.json and its 64-byte pin."""
    no_links(root)
    policy_path = root / "policy.json"
    lock_path = root / "policy.lock"
    no_links(policy_path)
    no_links(lock_path)
    raw = canonical_bytes(state)
    digest_bytes = _sha256(raw).encode("ascii")
    mode = 0o640 if group is not None else 0o600
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, mode)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
            raise Stop("Unsafe serving policy lock")
        if group is not None:
            os.fchown(fd, -1, group)
        os.fchmod(fd, mode)
        # Truncate first so split_gateway.serving_policy immediately rejects new
        # sends while waiting for existing shared-lock holders to drain.
        os.ftruncate(fd, 0)
        os.fsync(fd)
        # Never make a withdrawal durable while the old pin is still open.
        # Once durable, retries always use that envelope, even after a timeout.
        sync_directory(root)
        if persist:
            persist()
        deadline = time.monotonic() + DRAIN_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Stop("Reader drain timed out; policy fenced, retry publication") from None
                time.sleep(0.05)
        try:
            atomic(policy_path, raw, mode=mode, group=group)
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, digest_bytes) != len(digest_bytes):
                raise Stop("Incomplete serving policy pin write")
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    sync_directory(root)


def _check_monotonic_denials(prev: dict[str, Any], current: dict[str, Any]) -> None:
    for audience in AUDIENCES:
        prev_denied = set(prev["permissions"][audience]["denied"])
        curr_denied = set(current["permissions"][audience]["denied"])
        if not prev_denied <= curr_denied:
            raise Stop("Policy update dropped prior permissions denial")
    for gen_id, prev_grants in prev["generations"].items():
        if gen_id in current["generations"]:
            for audience in AUDIENCES:
                prev_denied = set(prev_grants[audience]["denied"])
                curr_denied = set(current["generations"][gen_id][audience]["denied"])
                if not prev_denied <= curr_denied:
                    raise Stop("Policy update dropped generation denial")


def _denial_history(authority: Path, *states: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    """Every denial each generation ever carried, even while a policy omits it."""
    path = authority / DENIAL_HISTORY
    history = read_json(path) if os.path.lexists(path) else {}
    for state in states:
        for generation, grants in state["generations"].items():
            row = history.setdefault(generation, {a: [] for a in AUDIENCES})
            for audience in AUDIENCES:
                row[audience] = sorted({*row[audience], *grants[audience]["denied"]})
    return history


def _check_permissions(state: dict[str, Any]) -> None:
    """Gateways enforce generation grants, so each must cover the policy floor."""
    for grants in state["generations"].values():
        for audience, required in state["permissions"].items():
            row = grants[audience]
            denied = set(row["denied"])
            if not denied.issuperset(required["denied"]):
                raise Stop("Policy dropped generation denial required by permissions")
            if any(
                item not in denied and row["deadlines"].get(item, end + 1) > end
                for item, end in required["deadlines"].items()
            ):
                raise Stop("Policy dropped generation deadline required by permissions")


def _check_successor(
    authority: Path,
    prev_raw: bytes,
    prev: dict[str, Any],
    state: dict[str, Any],
    *earlier: dict[str, Any],
) -> None:
    if (
        state["installation"] != prev["installation"]
        or state["previous"] != _sha256(prev_raw)
        or state["sequence"] != prev["sequence"] + 1
        or state["epoch"] < prev["epoch"]
    ):
        raise Stop("Stale or non-sequential policy update")
    _check_monotonic_denials(prev, state)
    for generation, denied in _denial_history(authority, *earlier, prev).items():
        grants = state["generations"].get(generation)
        if grants and any(not set(denied[a]) <= set(grants[a]["denied"]) for a in AUDIENCES):
            raise Stop("Policy update dropped generation denial")
    _check_permissions(state)


def _new_restriction(prev: dict[str, Any], state: dict[str, Any], now: int | None) -> bool:
    """Renewal of existing restrictions is not another withdrawal."""
    current = int(time.time()) if now is None else now

    def added(old: dict[str, Any], new: dict[str, Any]) -> bool:
        for audience in AUDIENCES:
            row = new[audience]
            before = old.get(audience, {})
            if set(row["denied"]) - set(before.get("denied", [])):
                return True
            if any(
                end <= current < before.get("deadlines", {}).get(item, float("inf"))
                for item, end in row["deadlines"].items()
            ):
                return True
        return False

    return added(prev["permissions"], state["permissions"]) or any(
        added(prev["generations"].get(generation, {}), grants)
        for generation, grants in state["generations"].items()
    )


def _deliver_alert(authority: Path, digest: str) -> None:
    cause = sys.exception()
    try:
        retry_alerts(authority, digest)
    except (Stop, OSError):
        if isinstance(cause, PolicyPending):
            raise PolicyPending(
                "Withdrawal unconfirmed; check protected owner alert route and retry"
            ) from None
        # Preserve the publication failure; the protected alert remains pending.


def _serving_matches(root: Path, state: dict[str, Any], group: int | None) -> bool:
    def matches(path: Path, expected: bytes) -> bool:
        if not path.is_file() or path.is_symlink():
            return False
        info = path.stat()
        return (
            info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == (0o640 if group is not None else 0o600)
            and (group is None or info.st_gid == group)
            and path.read_bytes() == expected
        )

    expected_raw = canonical_bytes(state)
    expected_pin = _sha256(expected_raw).encode("ascii")
    return matches(root / "policy.json", expected_raw) and matches(
        root / "policy.lock", expected_pin
    )


def _sync_serving_if_needed(root: Path, state: dict[str, Any], *, group: int | None = None) -> None:
    if not _serving_matches(root, state, group):
        write_serving_policy(root, state, group=group)


def _reader_group(inst: dict[str, Any], group: int | None) -> int | None:
    if "reader_gid" not in inst:
        return group
    stored = _strict_int(inst["reader_gid"], "reader group")
    if group is not None and group != stored:
        raise Stop("Unexpected reader group")
    return stored


def _legacy_exposure(root: Path, authority: Path) -> bool:
    """Before commitment, only a recorded stop with no legacy restart is safe."""
    # The links can disappear before stop succeeds, or disagree after a crash.
    return not (
        os.path.lexists(authority / SPLIT_ONLY)
        and os.path.lexists(authority / COMBINED_STOPPED)
        and not os.path.lexists(root / "current")
        and private_read(authority / COMBINED_STOPPED, max_bytes=8) == b"stopped\n"
    )


def _install_successor(
    root: Path,
    authority: Path,
    raw: bytes,
    state: dict[str, Any],
    policy_key: str,
    *,
    group: int | None,
    legacy: bool = False,
    alerts: ExitStack | None = None,
    now: int | None = None,
) -> None:
    """Persist a verified envelope, or finish its interrupted publication.

    A reserved policy can expire before it is served. Its direct successor then
    advances through it as history, with the pin closed throughout. The caller
    holds policy.lock. This never acknowledges the policy.
    """
    policy_file = authority / "policy.json"
    # Reserve the exact signed successor before closing the pin. A crash
    # between truncation and the live rename must never let bootstrap or a
    # replay of the predecessor reopen serving under the old permissions.
    next_file = authority / "policy-next"
    reserved = os.path.lexists(next_file)
    held = private_read(next_file, max_bytes=MAX_INPUT_BYTES) if reserved else raw
    prev_raw = private_read(policy_file, max_bytes=MAX_INPUT_BYTES)
    if raw != prev_raw:
        chain = [(prev_raw, verify_policy_envelope(prev_raw, policy_key, now=0))]
        if held != raw:
            if state["previous"] != _sha256(held):
                raise PolicyPending(PUBLICATION_PENDING)
            if held != prev_raw:
                held_state = verify_policy_envelope(held, policy_key, now=0)
                _check_successor(authority, *chain[-1], held_state)
                chain.append((held, held_state))
        _check_successor(authority, *chain[-1], state, *(s for _, s in chain[:-1]))
        history = _denial_history(authority, *(s for _, s in chain), state)
        if not reserved:
            atomic(next_file, raw)

        if legacy:
            # A plan can advance through a reservation interrupted before
            # enqueue. Persist the event even then. Only the receiver runs
            # the hook; the updater must never lend it service privileges.
            for (_, before), (envelope, after) in zip(chain, [*chain[1:], (raw, state)]):
                if _new_restriction(before, after, now):
                    digest = _sha256(envelope)
                    queue_alert(authority, digest)
                    if alerts is not None:
                        alerts.callback(_deliver_alert, authority, digest)

        def persist() -> None:
            # The pin is closed. Each step leaves a state this function resumes.
            if (
                not os.path.lexists(authority / "policy-ack")
                or os.path.lexists(authority.parent / SPLIT_PENDING)
                or not os.path.lexists(root / "current")
            ) and any(active_restrictions(envelope, now=now) for envelope, _ in chain):
                # Never erase a restriction that could have applied at an
                # interrupted stop, even if this successor extends the date.
                atomic(authority / SPLIT_ONLY, b"restricted adoption\n")
            if held != raw:
                # Preserve every ancestor before removing it. Do not charge
                # the held policy with denials from an unreserved successor.
                write_json(
                    authority / DENIAL_HISTORY, _denial_history(authority, *(s for _, s in chain))
                )
                atomic(policy_file, held)
                atomic(next_file, raw)
            write_json(authority / DENIAL_HISTORY, history)
            atomic(policy_file, raw)

        write_serving_policy(root, state, group=group, persist=persist)
    elif held != raw:
        raise PolicyPending(PUBLICATION_PENDING)
    else:
        if legacy and alerts is not None:
            alerts.callback(_deliver_alert, authority, _sha256(raw))
        _sync_serving_if_needed(root, state, group=group)
    if reserved or raw != prev_raw:
        next_file.unlink()
        sync_directory(authority)


def bootstrap_authority(
    root: Path,
    authority: Path,
    trust: AdoptionTrust,
    initial_envelope: bytes,
    *,
    now: int | None = None,
    group: int | None = None,
) -> dict[str, Any]:
    """Initialize split-authority once without ever downgrading existing live authority.

    An authenticated plan may also carry the direct signed successor of the live
    policy. Installing it follows the receiver's rules, so an expired policy
    never strands the host.
    """
    private_dir(authority)
    check_authority_dir(authority)
    sync_directory(authority.parent)
    with locked(authority / "policy.lock"):
        reserved = os.path.lexists(authority / "policy-next")
        inst_path = authority / "installation.json"
        key_path = authority / "verification-key.json"
        expected_inst: dict[str, Any] = {"id": trust.installation, "policy_key": trust.policy_key}
        expected_key = {"public_key": trust.adoption_key}
        inst = read_private_json(inst_path) if os.path.lexists(inst_path) else None
        if inst is not None:
            group = _reader_group(inst, group)
            if {k: v for k, v in inst.items() if k != "reader_gid"} != expected_inst:
                raise Stop("Existing split authority does not match trust anchor")
        if os.path.lexists(key_path) and read_private_json(key_path) != expected_key:
            raise Stop("Existing split authority does not match trust anchor")
        policy_file = authority / "policy.json"
        ack = authority / "policy-ack"
        if os.path.lexists(policy_file):
            live_raw = private_read(policy_file, max_bytes=MAX_INPUT_BYTES)
            state = verify_policy_envelope(initial_envelope, trust.policy_key, now=now)
            if reserved or state["previous"] == _sha256(live_raw):
                _install_successor(
                    root,
                    authority,
                    initial_envelope,
                    state,
                    trust.policy_key,
                    group=group,
                    legacy=_legacy_exposure(root, authority),
                    now=now,
                )
                live_raw = initial_envelope
        else:
            if reserved or any(
                os.path.lexists(p) for p in (ack, root / "policy.json", root / "policy.lock")
            ):
                raise Stop("Missing live split policy")
            live_raw = initial_envelope
        live_state = verify_policy_envelope(live_raw, trust.policy_key, now=now)
        if live_state["installation"] != trust.installation:
            raise Stop("Live policy installation mismatch")
        _check_permissions(live_state)
        if group is not None:
            expected_inst["reader_gid"] = group
        if inst != expected_inst:
            write_json(inst_path, expected_inst)
        if not os.path.lexists(key_path):
            write_json(key_path, expected_key)
        if not os.path.lexists(policy_file):
            atomic(authority / "initial-policy", _sha256(live_raw).encode())
            atomic(policy_file, live_raw)
        # The signed envelope itself survives a crash before either write.
        # Repair incomplete setup on retry, before publishing a serving pin.
        if active_restrictions(live_raw, now=now):
            atomic(authority / SPLIT_ONLY, b"restricted adoption\n")
        write_json(authority / DENIAL_HISTORY, _denial_history(authority, live_state))
        _sync_serving_if_needed(root, live_state, group=group)
        if (
            live_raw == initial_envelope
            and not os.path.lexists(authority / SPLIT_ONLY)
            and not os.path.lexists(ack)
            and private_read(authority / "initial-policy", max_bytes=64)
            == _sha256(live_raw).encode()
        ):
            atomic(ack, live_raw)
        return live_state


def _confirm_split(root: Path, authority: Path, inst: dict[str, Any]) -> None:
    """Require a fresh response from the installed slot under the published pin."""
    from site_update import READY, Site, split_release

    updates = authority.parent
    pending = updates / SPLIT_PENDING
    # The rollback target must keep every restriction too, not only this reader.
    for generation in _installed_generations(updates):
        check_grants(authority, generation)
    if os.path.lexists(pending):
        decision = read_private_json(pending)
        if decision.get("operation") != "adopt" or decision.get("phase") != "finalizing":
            raise PolicyPending("Switch unfinished; policy unconfirmed")
        installation, receipt = decision["installation"], decision["receipt"]
    else:
        if not all(os.path.lexists(updates / name) for name in (SPLIT_INSTALLATION, SPLIT_RECEIPT)):
            raise PolicyPending(
                "No confirmed split reader; combined serving cannot enforce withdrawals"
            )
        installation = read_private_json(updates / SPLIT_INSTALLATION)
        receipt = read_private_json(updates / SPLIT_RECEIPT)
    role = receipt["active_role"]
    if (
        role not in ("primary", "recovery")
        or receipt["phase"] != READY
        or installation["installation"] != inst["id"]
        or receipt["installation"] != inst["id"]
        or installation["policy_key"] != inst["policy_key"]
        or installation[role]
        != dict(commit=receipt["active_commit"], generation=receipt["active_generation"])
    ):
        raise Stop("Inconsistent split receipt")
    slot = installation[role]
    path = split_release(root, slot)
    if any((root / name).resolve() != path for name in ("current", "split-current")):
        raise Stop("Unexpected split reader pointer")
    domain = read_private_json(updates.parent.parent / "config.json")["domain"]
    Site.measure_slot(Site.address, domain, root, role, slot)


def _installed_generations(updates: Path) -> list[str]:
    """Both slots of a completed adoption, or of one already committed to finish."""
    installed, pending = updates / SPLIT_INSTALLATION, updates / SPLIT_PENDING
    installation: dict[str, Any] | None
    if os.path.lexists(installed):
        installation = read_private_json(installed)
    elif os.path.lexists(pending):
        installation = read_private_json(pending).get("installation")
    else:
        installation = None
    return [installation[r]["generation"] for r in ("primary", "recovery")] if installation else []


def publish_policy(
    root: Path,
    authority: Path,
    raw: bytes,
    *,
    operation_lock: Path | None = None,
    now: int | None = None,
    group: int | None = None,
) -> str:
    """Host receiver for signed v1 policy updates (including genealogy.withdraw)."""
    check_authority_dir(authority)
    # Deliver even if publication is interrupted or operation.lock is busy.
    # Never run an operator program while holding either policy or updater locks.
    with ExitStack() as alerts, locked(authority / "policy.lock"):
        inst = read_private_json(authority / "installation.json")
        group = _reader_group(inst, group)
        installation = _nonempty_str(inst.get("id"), "installation")
        policy_key = _hex(inst.get("policy_key"), 64, "policy_key")
        state = verify_policy_envelope(raw, policy_key, now=now)
        if state["installation"] != installation:
            raise Stop("Policy update targets another installation")

        policy_file = authority / "policy.json"
        if not os.path.lexists(policy_file):
            raise Stop("Missing live split policy")
        # Retiring a slot belongs to the split release controller. Until then an
        # omission would disable the reader that rollback depends on.
        installed = _installed_generations(authority.parent)
        if not set(installed) <= set(state["generations"]):
            raise Stop("Policy update omits an installed generation")
        required_lock = authority.parent.parent / "operation.lock"
        if operation_lock is not None and operation_lock != required_lock:
            raise Stop("Unexpected updater lock")
        legacy = not installed and _legacy_exposure(root, authority)
        _install_successor(
            root,
            authority,
            raw,
            state,
            policy_key,
            group=group,
            legacy=legacy,
            alerts=alerts,
            now=now,
        )
        if legacy:
            raise PolicyPending("Combined reader may still be serving; withdrawal unconfirmed")
        with locked(required_lock):
            _confirm_split(root, authority, inst)
            atomic(authority / "policy-ack", raw)
        return _sha256(raw)


def acknowledged_policy(authority: Path) -> dict[str, Any]:
    check_authority_dir(authority)
    inst = read_private_json(authority / "installation.json")
    policy_key = _hex(inst.get("policy_key"), 64, "policy_key")
    ack_raw = private_read(authority / "policy-ack", max_bytes=MAX_INPUT_BYTES)
    return verify_policy_envelope(ack_raw, policy_key, now=0)


def check_current_policy(
    root: Path,
    authority: Path,
    plan: AdoptionPlan,
    *,
    now: int | None = None,
    before_switch: Callable[[], None] | None = None,
    on_current: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Verify under policy.lock that live authority still authorizes this adoption plan.

    A plan signed for the exact live policy may proceed before that policy is
    acknowledged: starting the split reader is what makes it enforceable. Only
    pass on_current after proving that reader under the published pin. The
    acknowledgement follows that durable decision, never the reverse.
    """
    check_authority_dir(authority)
    with locked(authority / "policy.lock"):
        if os.path.lexists(authority / "policy-next"):
            raise PolicyPending(PUBLICATION_PENDING)
        inst = read_private_json(authority / "installation.json")
        installation = _nonempty_str(inst.get("id"), "installation")
        policy_key = _hex(inst.get("policy_key"), 64, "policy_key")
        if installation != plan.installation:
            raise Stop("Split authority installation mismatch")

        policy_file = authority / "policy.json"
        if not os.path.lexists(policy_file):
            raise Stop("Missing live split policy")
        live_raw = private_read(policy_file, max_bytes=MAX_INPUT_BYTES)
        live_state = verify_policy_envelope(live_raw, policy_key, now=now)

        # Confirm the serving gateway files match live authority.
        if not _serving_matches(root, live_state, _reader_group(inst, None)):
            raise Stop("Serving policy disagrees with split authority")

        ack_file = authority / "policy-ack"
        acknowledged = (
            os.path.lexists(ack_file)
            and private_read(ack_file, max_bytes=MAX_INPUT_BYTES) == live_raw
        )
        if not acknowledged and live_raw != plan.policy_envelope:
            raise PolicyPending("Pending policy update blocks switch")

        if (
            live_raw != plan.policy_envelope
            or live_state["installation"] != plan.installation
            or live_state["processed_head"] is not True
            or live_state["epoch"] != plan.policy_epoch
            or live_state["policy"] != plan.policy
            or live_state["deadline"] != plan.policy_deadline
            or live_state["head"] != plan.data_commit
            or live_state["proof"] != plan.proof
            or live_state["targets"]
            != {"primary": plan.primary.generation, "recovery": plan.recovery.generation}
        ):
            raise PolicySuperseded("Current policy supersedes adoption candidate")
        if before_switch:
            before_switch()  # Start the journaled switch without acknowledging enforcement.
        if on_current:
            on_current()
            if not acknowledged:
                atomic(ack_file, live_raw)
        return live_state
