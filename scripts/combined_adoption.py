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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from asset_transfer import sync_directory
from combined_preflight import SPLIT_STATE_NAMES
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from operation_files import Stop, atomic, locked, no_links, private_dir, private_read, write_json

from genealogy.model import canonical_bytes
from genealogy.publication_inputs import MAX_INPUT_BYTES, strict_json

ADOPTION_DOMAIN = b"genealogy/combined-adoption/v1\0"
POLICY_DOMAIN = b"genealogy/split-policy/v1\0"
AUDIENCES = ("public", "family")

SPLIT_INSTALLATION = "split-installation.json"
SPLIT_PENDING = "split-pending.json"
SPLIT_RECEIPT = "split-receipt.json"
SPLIT_AUTHORITY = "split-authority"
SPLIT_DELIVERIES = "split-deliveries"


class PolicyPending(Stop):
    """A withdrawal fence has landed while updater locks prevented acknowledgment."""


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


def read_private_json(path: Path) -> dict[str, Any]:
    raw = private_read(path, max_bytes=MAX_INPUT_BYTES)
    try:
        value = strict_json(raw)
    except ValueError:
        raise Stop("Invalid protected JSON document") from None
    if not isinstance(value, dict):
        raise Stop("Expected a protected JSON object")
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
    if not isinstance(previous, dict) or set(previous) != {"commit", "generation", "rows"}:
        raise Stop("Invalid combined predecessor release")
    _hex(previous["commit"], 40, "predecessor commit")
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


def validate_legacy_journals(updates: Path) -> None:
    """Validate existing host update journals read-only without modifying them."""
    no_links(updates)
    info = updates.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Stop("Unsafe updater state")
    pending = updates / "pending.json"
    if os.path.lexists(pending):
        if read_private_json(pending).get("phase") != "completed":
            raise Stop("Unfinished legacy operation")
    receipt = updates / "receipt.json"
    if os.path.lexists(receipt):
        read_private_json(receipt)
    for name in SPLIT_STATE_NAMES:
        entry = updates / name
        if os.path.lexists(entry) and entry.is_symlink():
            raise Stop("Symlink in split updater state")


def _check_authority_dir(authority: Path) -> None:
    no_links(authority)
    info = authority.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Stop("Unsafe split authority directory")


def write_serving_policy(root: Path, state: dict[str, Any], *, group: int | None = None) -> None:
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
        fcntl.flock(fd, fcntl.LOCK_EX)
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


def _sync_serving_if_needed(root: Path, state: dict[str, Any], *, group: int | None = None) -> None:
    expected_raw = canonical_bytes(state)
    expected_pin = _sha256(expected_raw).encode("ascii")
    policy_path = root / "policy.json"
    lock_path = root / "policy.lock"
    if (
        policy_path.is_file()
        and not policy_path.is_symlink()
        and lock_path.is_file()
        and not lock_path.is_symlink()
        and policy_path.read_bytes() == expected_raw
        and lock_path.read_bytes() == expected_pin
    ):
        return
    write_serving_policy(root, state, group=group)


def bootstrap_authority(
    root: Path,
    authority: Path,
    trust: AdoptionTrust,
    initial_envelope: bytes,
    *,
    now: int | None = None,
    group: int | None = None,
) -> dict[str, Any]:
    """Initialize split-authority once without ever downgrading existing live authority."""
    private_dir(authority)
    _check_authority_dir(authority)
    with locked(authority / "policy.lock"):
        inst_path = authority / "installation.json"
        key_path = authority / "verification-key.json"
        expected_inst = {"id": trust.installation, "policy_key": trust.policy_key}
        expected_key = {"public_key": trust.adoption_key}
        if os.path.lexists(inst_path) or os.path.lexists(key_path):
            if (
                not os.path.lexists(inst_path)
                or not os.path.lexists(key_path)
                or read_private_json(inst_path) != expected_inst
                or read_private_json(key_path) != expected_key
            ):
                raise Stop("Existing split authority does not match trust anchor")
        else:
            write_json(inst_path, expected_inst)
            write_json(key_path, expected_key)
            sync_directory(authority)

        policy_file = authority / "policy.json"
        if os.path.lexists(policy_file):
            live_raw = private_read(policy_file, max_bytes=MAX_INPUT_BYTES)
            live_state = verify_policy_envelope(live_raw, trust.policy_key, now=now)
            if live_state["installation"] != trust.installation:
                raise Stop("Live policy installation mismatch")
            _sync_serving_if_needed(root, live_state, group=group)
            return live_state

        initial_state = verify_policy_envelope(initial_envelope, trust.policy_key, now=now)
        if initial_state["installation"] != trust.installation:
            raise Stop("Initial policy installation mismatch")
        atomic(policy_file, initial_envelope)
        atomic(authority / "policy-ack", initial_envelope)
        sync_directory(authority)
        write_serving_policy(root, initial_state, group=group)
        return initial_state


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
    _check_authority_dir(authority)
    with locked(authority / "policy.lock"):
        inst = read_private_json(authority / "installation.json")
        installation = _nonempty_str(inst.get("id"), "installation")
        policy_key = _hex(inst.get("policy_key"), 64, "policy_key")
        state = verify_policy_envelope(raw, policy_key, now=now)
        if state["installation"] != installation:
            raise Stop("Policy update targets another installation")

        policy_file = authority / "policy.json"
        if os.path.lexists(policy_file):
            prev_raw = private_read(policy_file, max_bytes=MAX_INPUT_BYTES)
            if raw != prev_raw:
                prev_state = verify_policy_envelope(prev_raw, policy_key, now=0)
                if (
                    state["previous"] != _sha256(prev_raw)
                    or state["sequence"] != prev_state["sequence"] + 1
                    or state["epoch"] < prev_state["epoch"]
                ):
                    raise Stop("Stale or non-sequential policy update")
                _check_monotonic_denials(prev_state, state)
                atomic(policy_file, raw)
                sync_directory(authority)
                write_serving_policy(root, state, group=group)
            else:
                _sync_serving_if_needed(root, state, group=group)
        else:
            atomic(policy_file, raw)
            sync_directory(authority)
            write_serving_policy(root, state, group=group)

        if operation_lock is not None:
            try:
                with locked(operation_lock):
                    atomic(authority / "policy-ack", raw)
                    sync_directory(authority)
            except Stop:
                raise Stop("Policy fenced while updater holds operation lock") from None
        else:
            atomic(authority / "policy-ack", raw)
            sync_directory(authority)
        return _sha256(raw)


def acknowledged_policy(authority: Path) -> dict[str, Any]:
    _check_authority_dir(authority)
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
) -> dict[str, Any]:
    """Verify under policy.lock that live authority still authorizes this adoption plan."""
    _check_authority_dir(authority)
    with locked(authority / "policy.lock"):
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
        serving_path = root / "policy.json"
        serving_lock = root / "policy.lock"
        expected_serving = canonical_bytes(live_state)
        if (
            not serving_path.is_file()
            or serving_path.is_symlink()
            or not serving_lock.is_file()
            or serving_lock.is_symlink()
            or serving_path.read_bytes() != expected_serving
            or serving_lock.read_bytes() != _sha256(expected_serving).encode("ascii")
        ):
            raise Stop("Serving policy disagrees with split authority")

        ack_file = authority / "policy-ack"
        if (
            not os.path.lexists(ack_file)
            or private_read(ack_file, max_bytes=MAX_INPUT_BYTES) != live_raw
        ):
            raise PolicyPending("Pending policy update blocks switch")

        if (
            live_state["installation"] != plan.installation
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
        return live_state
