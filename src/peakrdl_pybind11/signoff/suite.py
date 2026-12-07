"""Derived reset and access-policy checks over a compact register database."""

from __future__ import annotations

from dataclasses import dataclass, fields

import numpy as np

from ..datadriven.database import READ, WRITE, RegisterDatabase
from ..errors import SideEffectError
from ..runtime.side_effects import check_read_allowed
from .adapter import FieldSpec, GroupSpec, Master, SignoffAdapter
from .evidence import FAILED, PASSED, PENDING, SKIPPED, UNCHECKED, Check, GroupResult, SignoffResult


@dataclass(frozen=True)
class RunConfig:
    """Hardware mutations require explicit permission, independently of transport.

    Domain names are allowlists: every annotated ancestor must be enabled.
    A skipped/disabled field gates its entire register to avoid collateral bus
    side effects. ``no_side_effects`` forbids writes as well as destructive reads.
    """

    power_domains: frozenset[str] = frozenset()
    security_domains: frozenset[str] = frozenset()
    hardware: bool = False
    allow_writes: bool = False
    destructive_reads: bool = False
    no_side_effects: bool = False
    batch_size: int = 65536


@dataclass
class _ReadProbe:
    on_read: str
    path: str = "signoff"

    @property
    def info(self) -> _ReadProbe:
        return self


def _gated(group: GroupSpec, config: RunConfig) -> str:
    reasons = [f"signoff_skip: {reason or 'explicitly excluded'}" for reason in group.skip_reasons]
    for domain in group.power_domains:
        if domain not in config.power_domains:
            reasons.append(f"power domain not enabled: {domain}")
    for domain in group.security_domains:
        if domain not in config.security_domains:
            reasons.append(f"security domain not enabled: {domain}")
    return "; ".join(reasons)


def _fill(result: GroupResult, status: int, reason: str) -> None:
    for check in (*result.reset, *result.access):
        check.statuses.fill(status)
        check.reason = reason
    result.register_statuses.fill(status)


def _compare(check: Check, observed: np.ndarray, expected: np.ndarray | int, phase: str) -> None:
    failed = np.flatnonzero(observed != expected)
    if not len(failed):
        return
    check.statuses[failed] = FAILED
    for offset in failed:
        index = int(offset)
        if index not in check.failures:
            check.failures[index] = {
                "expected": int(expected[index]) if isinstance(expected, np.ndarray) else int(expected),
                "observed": int(observed[index]),
                "phase": phase,
            }
            check.reasons[index] = f"{phase}: value differs from the RDL policy"


def _after_read(group: GroupSpec, values: np.ndarray) -> np.ndarray:
    clear, set_bits = 0, 0
    for field in group.fields:
        if field.access & READ:
            if field.on_read == "rclr":
                clear |= field.mask
            elif field.on_read == "rset":
                set_bits |= field.mask
    if not (clear or set_bits):
        return values
    return (values & (((1 << (group.width * 8)) - 1) ^ clear)) | set_bits


def _expected_write(group: GroupSpec, current: np.ndarray, payload: np.ndarray, phase: int) -> np.ndarray:
    """Reference equations, independent of the simulator implementation."""
    expected = current.copy()
    full_mask = (1 << (group.width * 8)) - 1
    for field in group.fields:
        if not field.access & WRITE or (field.sw in ("rw1", "w1") and phase > 0):
            continue
        limit = (1 << field.width) - 1
        old = (current >> field.lsb) & limit
        written = (payload >> field.lsb) & limit
        token = field.on_write
        if token in ("woclr", "wzc"):
            value = old & (limit ^ written if token == "woclr" else written)
        elif token in ("woset", "wzs"):
            value = old | (written if token == "woset" else limit ^ written)
        elif token in ("wot", "wzt"):
            value = old ^ (written if token == "wot" else limit ^ written)
        elif token == "wclr":
            value = np.zeros_like(old)
        elif token == "wset":
            value = np.full_like(old, limit)
        else:
            value = written
        expected = (expected & (full_mask ^ field.mask)) | (value << field.lsb)
    return expected


def _slice(values: np.ndarray, field: FieldSpec) -> np.ndarray:
    return (values >> field.lsb) & ((1 << field.width) - 1)


def _transport_failure(result: GroupResult, error: Exception, operation: str) -> None:
    # A report boundary, not a retry/fallback: all checks in this transport
    # batch are failed, and no more accesses to this register group are made.
    _fill(result, FAILED, f"{operation} raised {type(error).__name__}: {error}")


def run(
    database: RegisterDatabase | SignoffAdapter,
    master: Master | None = None,
    *,
    config: RunConfig | None = None,
) -> SignoffResult:
    """Run derived checks. No reset command, hardware event, or implicit retry.

    The caller must reset/quiesce hardware beforehand. Every field receives one
    final result containing separate reset/access evidence. Write-only and
    unsensitized policies are honestly unchecked, never assumed to pass.
    """
    config = config or RunConfig()
    if isinstance(database, SignoffAdapter):
        if master is not None:
            raise ValueError("Pass a master either to the adapter or run(), not both")
        adapter = database
    else:
        if master is None:
            raise ValueError("A master is required; use PolicySimulator(database) for simulation")
        existing = getattr(master, "layout", None)
        adapter = (
            existing
            if isinstance(existing, SignoffAdapter)
            and existing.database is database
            and existing.master is master
            and existing.batch_size == config.batch_size
            else SignoffAdapter(database, master, batch_size=config.batch_size)
        )
    results = [
        GroupResult(
            [Check(np.full(len(indices), PENDING, dtype=np.uint8)) for _ in spec.fields],
            [Check(np.full(len(indices), PENDING, dtype=np.uint8)) for _ in spec.fields],
            np.full(len(indices), PENDING, dtype=np.uint8),
        )
        for spec, indices in zip(adapter.groups, adapter.indices, strict=True)
    ]
    safe, destructive = [], []
    for group_id, (group, result) in enumerate(zip(adapter.groups, results, strict=True)):
        reason = _gated(group, config)
        if reason:
            _fill(result, SKIPPED, reason)
            continue
        if not group.fields:
            _fill(result, UNCHECKED, "register has no fields")
            continue
        effects = {f.on_read for f in group.fields if f.access & READ and f.on_read}
        if "ruser" in effects:
            _fill(result, UNCHECKED, "user-defined read side effect has no derived oracle")
            continue
        if effects:
            if config.no_side_effects:
                reason = "no_side_effects forbids destructive register reads"
            elif not config.destructive_reads:
                reason = "destructive reads require explicit opt-in"
            else:
                try:
                    check_read_allowed(_ReadProbe(next(iter(effects))))
                except SideEffectError:
                    reason = "active no_side_effects context forbids destructive register reads"
            if reason:
                _fill(result, SKIPPED, reason)
                continue
            destructive.append(group_id)
        else:
            safe.append(group_id)

    # Read-only/reset observations precede every write. Destructive registers
    # are processed only after all non-destructive registers have finished.
    safe.sort(key=lambda i: any(f.access & WRITE for f in adapter.groups[i].fields))
    baselines: dict[int, np.ndarray] = {}

    def initial_read(group_id: int) -> None:
        group, result, indices = adapter.groups[group_id], results[group_id], adapter.indices[group_id]
        if not any(f.access & READ for f in group.fields):
            _fill(result, UNCHECKED, "write-only register cannot be observed through a master")
            return
        try:
            observed = adapter.read_many(indices)
        except Exception as error:
            _transport_failure(result, error, "initial read_many")
            return
        baselines[group_id] = observed
        for field, reset, access in zip(group.fields, result.reset, result.access, strict=True):
            access.statuses.fill(UNCHECKED)
            access.reason = "access-policy write probes were not enabled"
            if not field.access & READ:
                reset.statuses.fill(UNCHECKED)
                reset.reason = "field is not software-readable"
            elif field.reset is None:
                reset.statuses.fill(UNCHECKED)
                reset.reason = "field has no constant RDL reset; reset value is unchecked"
            else:
                reset.statuses.fill(PASSED)
                _compare(reset, _slice(observed, field), field.reset, "reset")

    def access_checks(group_id: int) -> None:
        if group_id not in baselines:
            return
        group, result, indices = adapter.groups[group_id], results[group_id], adapter.indices[group_id]
        initial = baselines.pop(group_id)
        expected = _after_read(group, initial)
        effects = any(f.on_read for f in group.fields if f.access & READ)
        read_proven = {
            i: np.zeros(len(indices), dtype=bool)
            for i, field in enumerate(group.fields)
            if field.on_read in ("rclr", "rset") and field.access & READ
        }

        def prove_reads(before: np.ndarray) -> None:
            for i, proven in read_proven.items():
                field = group.fields[i]
                target = (1 << field.width) - 1 if field.on_read == "rclr" else 0
                proven |= _slice(before, field) == target

        def compare_access(observed: np.ndarray, reference: np.ndarray, phase: str) -> None:
            for field, check in zip(group.fields, result.access, strict=True):
                if field.access & READ:
                    _compare(check, _slice(observed, field), _slice(reference, field), phase)

        if effects:
            prove_reads(initial)
            try:
                observed = adapter.read_many(indices)
            except Exception as error:
                _transport_failure(result, error, "destructive read_many")
                return
            compare_access(observed, expected, "read side effect")
            prove_reads(expected)
            expected = _after_read(group, expected)

        writes_allowed = not config.no_side_effects and (not config.hardware or config.allow_writes)
        write_blockers = [
            "user-defined write side effect" if f.on_write == "wuser" else "singlepulse hardware timing"
            for f in group.fields
            if f.access & WRITE and (f.on_write == "wuser" or f.singlepulse)
        ]
        if config.hardware and any(f.access & WRITE and not f.access & READ for f in group.fields):
            write_blockers.append("unobservable write-only sibling cannot be safely preserved")
        if not writes_allowed or write_blockers:
            reason = (
                "no_side_effects forbids write probes"
                if config.no_side_effects
                else "; ".join(write_blockers)
                if write_blockers
                else "hardware write probes require allow_writes"
            )
            for check in result.access:
                check.reason = reason
            return

        for field, check in zip(group.fields, result.access, strict=True):
            if field.access & READ:
                check.statuses[check.statuses != FAILED] = PASSED
            else:
                check.reason = "write-only field behavior cannot be observed through a master"
        full_mask = (1 << (group.width * 8)) - 1
        declared = sum(f.mask for f in group.fields)
        reserved = initial & (full_mask ^ declared)
        patterns = (
            initial ^ declared,
            reserved,
            reserved | declared,
            reserved | (declared & (full_mask // 3)),
        )
        # A write proves a field's policy only if the reference predicts every
        # field bit changes; otherwise a transport ignoring it could match.
        write_proven = {
            i: np.zeros(len(indices), dtype=bool)
            for i, field in enumerate(group.fields)
            if field.access & READ and field.access & WRITE
        }
        for phase, payload in enumerate(patterns):
            reference = _expected_write(group, expected, payload, phase)
            flipped = expected ^ reference
            for i, proven in write_proven.items():
                field = group.fields[i]
                proven |= _slice(flipped, field) == (1 << field.width) - 1
            try:
                adapter.write_many(indices, payload)
                observed = adapter.read_many(indices)
            except Exception as error:
                _transport_failure(result, error, "access-policy batch")
                return
            compare_access(observed, reference, f"write pattern {phase}")
            prove_reads(reference)
            expected = _after_read(group, reference)
            if effects:
                try:
                    observed = adapter.read_many(indices)
                except Exception as error:
                    _transport_failure(result, error, "read-side-effect verification")
                    return
                compare_access(observed, expected, f"read side effect after write pattern {phase}")
                expected = _after_read(group, expected)
        for proven_set, reason in (
            (read_proven, "read-side-effect precondition not sensitized for every field bit"),
            (write_proven, "write precondition not sensitized: no write changed every field bit"),
        ):
            for i, proven in proven_set.items():
                check = result.access[i]
                unproven = ~proven & (check.statuses != FAILED)
                check.statuses[unproven] = UNCHECKED
                if np.any(unproven):
                    check.reason = reason

    for group_id in safe:
        initial_read(group_id)
    for group_id in safe:
        access_checks(group_id)
    for group_id in destructive:
        initial_read(group_id)
        access_checks(group_id)
    for group, result in zip(adapter.groups, results, strict=True):
        if group.fields:
            result.register_statuses = np.maximum.reduce(
                [result.field_statuses(i) for i in range(len(group.fields))]
            )
    serialized_config: dict[str, object] = {
        field.name: getattr(config, field.name) for field in fields(config)
    }
    serialized_config["power_domains"] = sorted(config.power_domains)
    serialized_config["security_domains"] = sorted(config.security_domains)
    return SignoffResult(adapter, results, serialized_config)
