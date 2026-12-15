"""Compact results with closing coverage and streaming JSON/JUnit evidence."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import queue
import re
import subprocess
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from typing import Generic, TextIO, TypeVar
from xml.sax.saxutils import escape, quoteattr

import numpy as np

from .. import __version__
from ..datadriven.database import FIELD, REGISTER, RegisterDatabase
from .adapter import SignoffAdapter, database_totals

_T = TypeVar("_T")

PENDING, PASSED, SKIPPED, UNCHECKED, FAILED = range(5)
STATUS_NAMES = ("pending", "passed", "skipped", "unchecked", "failed")


class AccountingError(RuntimeError):
    """Evidence omitted or misclassified the DB's register/field/memory population."""


@dataclass
class Check:
    statuses: np.ndarray
    reason: str = ""
    failures: dict[int, dict[str, object]] = field(default_factory=dict)
    reasons: dict[int, str] = field(default_factory=dict)

    def record(self, offset: int) -> dict[str, object]:
        status = int(self.statuses[offset])
        result: dict[str, object] = {"status": STATUS_NAMES[status]}
        if status != PASSED:
            result["reason"] = self.reasons.get(offset, self.reason)
        if offset in self.failures:
            result.update(self.failures[offset])
        return result


@dataclass
class GroupResult:
    reset: list[Check]
    access: list[Check]
    register_statuses: np.ndarray

    def field_statuses(self, index: int) -> np.ndarray:
        return np.maximum(self.reset[index].statuses, self.access[index].statuses)


@dataclass(frozen=True)
class Coverage:
    total: int
    passed: int
    failed: int
    skipped: int
    unchecked: int

    @property
    def closed(self) -> bool:
        return self.passed + self.failed + self.skipped + self.unchecked == self.total


def _coverage(counts: np.ndarray, total: int) -> Coverage:
    return Coverage(
        total, int(counts[PASSED]), int(counts[FAILED]), int(counts[SKIPPED]), int(counts[UNCHECKED])
    )


def _source_git_revision(sources: dict[str, str]) -> str | None:
    # Git discovery belongs to evidence collection, not every DB export.
    # Exported source hashes remain authoritative if the checkout later moves.
    parents = {str(Path(filename).parent) for filename in sources}
    for parent in sorted(parents):
        try:
            result = subprocess.run(
                ["git", "-C", parent, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
            )
        except FileNotFoundError:
            return None
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def _require_explained(
    statuses: np.ndarray,
    expected_count: int,
    reason: str,
    reasons: dict[int, str],
    *,
    missing: str,
    invalid: str,
    unexplained: str,
) -> None:
    """Statuses must cover ``expected_count`` items, be final, and explain every non-pass."""
    if len(statuses) != expected_count or np.any(statuses == PENDING):
        raise AccountingError(missing)
    if np.any(statuses > FAILED):
        raise AccountingError(invalid)
    needs_reason = np.isin(statuses, (SKIPPED, UNCHECKED, FAILED))
    if np.any(needs_reason) and not reason:
        if any(int(j) not in reasons for j in np.flatnonzero(needs_reason)):
            raise AccountingError(unexplained)


class SignoffResult:
    def __init__(self, adapter: SignoffAdapter, groups: list[GroupResult], config: dict[str, object]) -> None:
        self.adapter, self.groups, self.config = adapter, groups, config
        self.created = datetime.now(timezone.utc).isoformat()
        database = adapter.database
        self.memories = Check(
            np.full(database.memory_count, UNCHECKED, dtype=np.uint8),
            "Memory contents not exercised: no RDL reset value or derived memory-pattern oracle",
        )
        digest = hashlib.sha256()
        for table in (database.types, database.edges, database.dims):
            digest.update(table)
        digest.update(json.dumps(database.metadata, sort_keys=True, separators=(",", ":")).encode())
        sources = database.metadata.get("sources", {})
        recorded_revision = database.metadata.get("git_revision")
        revision = recorded_revision or _source_git_revision(sources)
        self.revision = {
            "sources": sources,
            "git_revision": revision,
            "git_revision_basis": "database" if recorded_revision else "run" if revision else "unavailable",
            "tool_version": __version__,
            "database_sha256": digest.hexdigest(),
        }
        self.assert_accounting()

    def assert_accounting(self) -> dict[str, Coverage]:
        """Fail unless every register, field and memory window has exactly one explained status."""
        expected_registers, expected_fields = database_totals(self.adapter.database)
        register_counts, field_counts = np.zeros(5, dtype=np.int64), np.zeros(5, dtype=np.int64)
        if len(self.groups) != len(self.adapter.groups):
            raise AccountingError("Result group count differs from the database")
        for spec, indices, result in zip(self.adapter.groups, self.adapter.indices, self.groups, strict=True):
            if len(result.register_statuses) != len(indices):
                raise AccountingError("Register result count differs from the database")
            if len(result.reset) != len(spec.fields) or len(result.access) != len(spec.fields):
                raise AccountingError("Field result count differs from the database")
            if np.any(result.register_statuses == PENDING):
                raise AccountingError("Pending register results remain")
            if np.any(result.register_statuses > FAILED):
                raise AccountingError("Invalid register result status")
            register_counts += np.bincount(result.register_statuses, minlength=5)
            for i in range(len(spec.fields)):
                for check in (result.reset[i], result.access[i]):
                    _require_explained(
                        check.statuses,
                        len(indices),
                        check.reason,
                        check.reasons,
                        missing="Missing or pending field checks remain",
                        invalid="Invalid field result status",
                        unexplained="A non-passed field check has no reason",
                    )
                field_counts += np.bincount(result.field_statuses(i), minlength=5)
        expected_memories = self.adapter.database.memory_count
        _require_explained(
            self.memories.statuses,
            expected_memories,
            self.memories.reason,
            self.memories.reasons,
            missing="Missing or pending memory results remain",
            invalid="Invalid memory result status",
            unexplained="A non-passed memory result has no reason",
        )
        coverage = {
            "registers": _coverage(register_counts, expected_registers),
            "fields": _coverage(field_counts, expected_fields),
            "memories": _coverage(np.bincount(self.memories.statuses, minlength=5), expected_memories),
        }
        if not all(c.closed for c in coverage.values()):
            raise AccountingError("passed + failed + skipped + unchecked does not equal database totals")
        return coverage

    @property
    def coverage(self) -> dict[str, Coverage]:
        return self.assert_accounting()

    @property
    def successful(self) -> bool:
        return not any(c.failed for c in self.coverage.values())

    def records(self) -> Iterator[dict[str, object]]:
        """One record per register, field and memory window, never per memory word."""
        adapter = self.adapter
        count = 0
        for index, (path, address) in enumerate(adapter.iter_paths()):
            if index >= len(adapter.addresses) or address != int(adapter.addresses[index]):
                raise AccountingError("Evidence paths do not match the database address layout")
            group_id, offset = int(adapter.group_ids[index]), int(adapter.group_offsets[index])
            yield from self._register_records(group_id, offset, path, address)
            count += 1
        if count != len(adapter.addresses):
            raise AccountingError("Evidence path enumeration omitted registers")
        yield from self._memory_records()

    def _register_records(
        self, group_id: int, offset: int, path: str, address: object
    ) -> list[dict[str, object]]:
        """The register record followed by its field records."""
        spec, result = self.adapter.groups[group_id], self.groups[group_id]
        fields: list[dict[str, object]] = []
        for f, field_spec in enumerate(spec.fields):
            reset, access = result.reset[f].record(offset), result.access[f].record(offset)
            status = STATUS_NAMES[
                max(int(result.reset[f].statuses[offset]), int(result.access[f].statuses[offset]))
            ]
            reasons = [str(c["reason"]) for c in (reset, access) if "reason" in c]
            fields.append(
                {
                    "kind": "field",
                    "path": f"{path}.{field_spec.name}",
                    "address": address,
                    "lsb": field_spec.lsb,
                    "width": field_spec.width,
                    "status": status,
                    "reason": "; ".join(dict.fromkeys(reasons)),
                    "checks": {"reset": reset, "access": access},
                }
            )
        reasons = [str(f["reason"]) for f in fields if f["status"] != "passed"]
        register: dict[str, object] = {
            "kind": "register",
            "path": path,
            "address": address,
            "status": STATUS_NAMES[int(result.register_statuses[offset])],
            "reason": "; ".join(dict.fromkeys(reasons)) if fields else "register has no fields",
        }
        return [register, *fields]

    def _memory_records(self) -> Iterator[dict[str, object]]:
        count = 0
        for index, (path, address, type_id) in enumerate(self.adapter.iter_memory_paths()):
            if index >= len(self.memories.statuses):
                raise AccountingError("Evidence contains more memory windows than database totals")
            row = self.adapter.database.types[type_id]
            meta = self.adapter.database.type_metadata[type_id]
            yield {
                "kind": "memory",
                "path": path,
                "address": address,
                "size_bytes": int(row["size"]),
                "width": int(row["width"]),
                "entries": meta.get("entries"),
                "access": meta.get("sw", "unknown"),
                **self.memories.record(index),
            }
            count += 1
        if count != len(self.memories.statuses):
            raise AccountingError("Evidence path enumeration omitted memory windows")

    def _outcomes(self) -> _Outcomes:
        """Classify every register by its exact status row, so equal rows share serialization."""
        adapter = self.adapter
        template_ids = np.full(len(adapter.addresses), -1, dtype=np.int32)
        representatives: list[tuple[int, int]] = []
        peaks: list[int] = []
        groups = zip(adapter.groups, adapter.indices, self.groups, strict=True)
        for group_id, (spec, indices, result) in enumerate(groups):
            codes = np.empty((len(indices), 1 + 2 * len(spec.fields)), dtype=np.uint8)
            codes[:, 0] = result.register_statuses
            irregular = np.zeros(len(indices), dtype=bool)
            for f in range(len(spec.fields)):
                codes[:, 1 + 2 * f] = result.reset[f].statuses
                codes[:, 2 + 2 * f] = result.access[f].statuses
                for check in (result.reset[f], result.access[f]):
                    # Per-offset reasons and failure details make a record unique.
                    for table in (check.failures, check.reasons):
                        irregular[np.fromiter(table, dtype=np.int64, count=len(table))] = True
            offsets = np.flatnonzero(~irregular) if irregular.any() else None
            rows = codes if offsets is None else codes[offsets]
            if not len(rows):
                continue
            if all(rows[:, k].min() == rows[:, k].max() for k in range(rows.shape[1])):
                first, inverse = np.zeros(1, dtype=np.int64), 0  # uniform group: no sort
            else:
                keys = np.ascontiguousarray(rows).view(np.dtype((np.void, rows.shape[1]))).ravel()
                _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
                inverse = inverse.reshape(-1)
            template_ids[indices if offsets is None else indices[offsets]] = inverse + len(representatives)
            representatives.extend((group_id, int(o if offsets is None else offsets[o])) for o in first)
            peaks.extend(rows[first].max(axis=1).tolist())
        return _Outcomes(template_ids, representatives, np.array(peaks, dtype=np.uint8))

    def write_reports(
        self, directory: str | Path, *, detail: str = "full", compress: bool = False
    ) -> tuple[Path, Path]:
        """Write both reports in one streaming pass, with bounded record memory.

        ``detail="full"`` lists every register and field record. ``"failures"``
        lists every non-passed register (with its fields) in full and records
        passed registers as ``register_range`` entries; ``"summary"`` also folds
        skipped and unchecked registers into ranges, listing only failures. A
        range covers consecutive instances of one array site with an identical
        outcome, so every instance remains accounted for exactly once.
        ``compress`` writes gzip files (``signoff.json.gz``/``signoff.xml.gz``).
        """
        if detail not in DETAILS:
            raise ValueError(f"detail must be one of {', '.join(DETAILS)}")
        coverage = {name: asdict(value) for name, value in self.coverage.items()}
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        suffix = ".gz" if compress else ""
        json_path, xml_path = directory / f"signoff.json{suffix}", directory / f"signoff.xml{suffix}"
        total = sum(c["total"] for c in coverage.values())
        failed = sum(c["failed"] for c in coverage.values())
        skipped = sum(c["skipped"] + c["unchecked"] for c in coverage.values())
        header: dict[str, object] = {
            "schema_version": 1,
            "created": self.created,
            "revision": self.revision,
            "config": self.config,
            "coverage": coverage,
            "accounting_closed": True,
            "successful": failed == 0,
        }
        properties: dict[str, object] = dict(self.revision)
        outcomes = self._outcomes()
        plan = None
        if detail != "full":
            plan = self._plan(outcomes, _LISTED_FROM[detail], coverage)
            header["evidence_detail"] = properties["evidence_detail"] = detail
            header["accounting"] = properties["accounting"] = plan.accounting
        with _open_report(json_path, compress) as js, _open_report(xml_path, compress) as xml:
            js.write(json.dumps(header, separators=(",", ":"))[:-1] + ',"results":[')
            xml.write('<?xml version="1.0" encoding="utf-8"?>\n')
            xml.write(
                f'<testsuite name="SystemRDL signoff" tests="{total}" failures="{failed}" skipped="{skipped}">'
            )
            xml.write("<properties>")
            for name, value in properties.items():
                xml.write(f"<property name={quoteattr(name)} value={quoteattr(json.dumps(value))}/>")
            xml.write("</properties>")
            out = _RecordStream(js, xml)
            seen = (
                self._write_full(out, outcomes) if plan is None else self._write_compact(out, outcomes, plan)
            )
            for record in self._memory_records():
                out.add(_json_record(record), _xml_record(record, f"{record['address']:#x}"))
                seen += 1
            out.flush()
            if seen != total:
                raise AccountingError("Serialized evidence count differs from database totals")
            js.write("]}\n")
            xml.write("</testsuite>\n")
        return json_path, xml_path

    def _templates(self, outcomes: _Outcomes) -> _BoundedCache[tuple[str, str]] | None:
        """Per status row, %-templates of the serialized register and field records.

        They are rendered from the per-record serializer with sentinel path and
        address, so templated output is identical to serializing each record.
        Paths need escaping only for names outside RDL identifiers; those designs
        serialize every record individually. Templates are built on first use and
        at most ``_TEMPLATE_LIMIT`` are kept, so designs with many distinct status
        rows do not hold serialized text for every row at once.
        """
        database = self.adapter.database
        names = {database.strings[int(i)] for i in np.unique(database.edges["name"])} | {database.name}
        if not all(_PLAIN_NAME.fullmatch(name) for name in names):
            return None

        def build(t: int) -> tuple[str, str]:
            records = self._register_records(*outcomes.representatives[t], _PATH, _ADDRESS)
            return (
                _template("".join(_json_record(r) for r in records)),
                _template("".join(_xml_record(r, _HEX) for r in records)),
            )

        return _BoundedCache(build, _TEMPLATE_LIMIT)

    def _serialize_register(self, index: int, path: str, address: int) -> tuple[str, str]:
        adapter = self.adapter
        records = self._register_records(
            int(adapter.group_ids[index]), int(adapter.group_offsets[index]), path, address
        )
        hex_address = f"{address:#x}"
        return "".join(_json_record(r) for r in records), "".join(
            _xml_record(r, hex_address) for r in records
        )

    def _write_full(self, out: _RecordStream, outcomes: _Outcomes) -> int:
        adapter = self.adapter
        addresses, count = adapter.addresses, len(adapter.addresses)
        templates = self._templates(outcomes)
        template_ids = outcomes.template_ids if templates is not None else np.full(count, -1)
        js, xml = out.json_parts, out.xml_parts
        position = 0
        for chunk in _register_chunks(adapter.database):
            end = position + len(chunk)
            walked = np.fromiter((address for _, address in chunk), dtype=np.uint64, count=len(chunk))
            if end > count or not np.array_equal(walked, addresses[position:end]):
                raise AccountingError("Evidence paths do not match the database address layout")
            rows = zip(chunk, template_ids[position:end].tolist(), strict=True)
            for i, ((path, address), t) in enumerate(rows):
                if t >= 0:
                    json_template, xml_template = templates[t]  # type: ignore[index]
                    values = {"p": path, "a": address}
                    js.append(json_template % values)
                    xml.append(xml_template % values)
                else:
                    out.add(*self._serialize_register(position + i, path, address))
            position = end
            if len(js) >= _FLUSH:
                out.flush()
        if position != count:
            raise AccountingError("Evidence path enumeration omitted registers")
        return count + int(_field_counts(adapter)[adapter.group_ids].sum())

    def _plan(self, outcomes: _Outcomes, threshold: int, coverage: dict[str, dict[str, int]]) -> _Plan:
        """Map every array-site instance to its register exactly once, then choose ranges."""
        adapter = self.adapter
        count = len(adapter.addresses)
        sizes: list[int] = []
        chunks: list[np.ndarray] = []
        scalars: list[int] = []
        for _, _, address, dimensions, strides in _register_sites(adapter.database):
            if not dimensions:
                scalars.append(address)
                sizes.append(1)
                continue
            if scalars:
                chunks.append(np.array(scalars, dtype=np.uint64))
                scalars = []
            site = np.array([address], dtype=np.uint64)
            for size, stride in zip(dimensions, strides, strict=True):
                site = (
                    site[:, None] + np.arange(size, dtype=np.uint64)[None, :] * np.uint64(stride)
                ).reshape(-1)
            chunks.append(site)
            sizes.append(len(site))
        if scalars:
            chunks.append(np.array(scalars, dtype=np.uint64))
        starts = np.zeros(len(sizes) + 1, dtype=np.int64)
        np.cumsum(sizes, out=starts[1:])
        if starts[-1] != count:
            raise AccountingError("Evidence path enumeration omitted registers")
        site_addresses = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.uint64)
        index = np.minimum(np.searchsorted(adapter.addresses, site_addresses), max(count - 1, 0))
        if count and np.any(adapter.addresses[index] != site_addresses):
            raise AccountingError("Evidence paths do not match the database address layout")
        seen = np.zeros(count, dtype=bool)
        seen[index] = True
        if not seen.all():
            raise AccountingError("Evidence path enumeration omitted registers")
        template_ids = outcomes.template_ids[index]
        peaks = np.where(
            template_ids >= 0,
            outcomes.peaks[np.maximum(template_ids, 0)] if len(outcomes.peaks) else 0,
            _IRREGULAR,
        )
        listed = peaks >= threshold
        keys = np.where(listed, -1, template_ids)
        bounds = np.union1d(starts[:-1], np.flatnonzero(keys[1:] != keys[:-1]) + 1)
        # With no registers (a memory-only map) there are no ranges at all.
        stops = np.append(bounds[1:], count) if len(bounds) else bounds
        ranged = keys[bounds] >= 0
        positions = np.concatenate([bounds[ranged], np.flatnonzero(listed)])
        ends = np.concatenate([stops[ranged], np.full(int(listed.sum()), -1, dtype=np.int64)])
        order = np.argsort(positions, kind="stable")
        fields_per_register = _field_counts(adapter)[adapter.group_ids[index]]
        listed_registers, listed_fields = int(listed.sum()), int(fields_per_register[listed].sum())
        totals = {name: int(coverage[name]["total"]) for name in ("registers", "fields", "memories")}
        accounting = {
            "registers": {
                "listed": listed_registers,
                "ranged": count - listed_registers,
                "total": totals["registers"],
            },
            "fields": {
                "listed": listed_fields,
                "ranged": int(fields_per_register.sum()) - listed_fields,
                "total": totals["fields"],
            },
            "memories": {"listed": totals["memories"], "ranged": 0, "total": totals["memories"]},
        }
        return _Plan(starts, positions[order], ends[order], index, template_ids, accounting)

    def _write_compact(self, out: _RecordStream, outcomes: _Outcomes, plan: _Plan) -> int:
        templates = self._templates(outcomes)
        sites = _register_sites(self.adapter.database)
        site: _Site = ("", "", 0, (), ())
        site_index, base, next_start, starts = -1, 0, 0, plan.starts.tolist()
        ranges = _BoundedCache(lambda t: self._range_outcome(*outcomes.representatives[t]), _TEMPLATE_LIMIT)
        field_counts = _field_counts(self.adapter)
        seen = 0
        for first in range(0, len(plan.positions), _FLUSH):
            chunk = plan.positions[first : first + _FLUSH]
            indices = plan.index[chunk]
            rows = zip(
                chunk.tolist(),
                plan.ends[first : first + _FLUSH].tolist(),
                plan.template_ids[chunk].tolist(),
                indices.tolist(),
                field_counts[self.adapter.group_ids[indices]].tolist(),
                strict=True,
            )
            for position, end, t, index, fields in rows:
                while position >= next_start:
                    site = next(sites)
                    site_index += 1
                    base, next_start = starts[site_index], starts[site_index + 1]
                if end < 0:
                    path, address = _instance(site, position - base)
                    if t >= 0 and templates is not None:
                        values = {"p": path, "a": address}
                        out.add(templates[t][0] % values, templates[t][1] % values)
                    else:
                        out.add(*self._serialize_register(index, path, address))
                    seen += 1 + fields
                    continue
                field_count, json_tail, xml_tail = ranges[t]
                start, stop = position - base, end - base
                first_path, first_address = _instance(site, start)
                last_path, last_address = _instance(site, stop - 1)
                count = stop - start
                head = (
                    f'{{"kind":"register_range","path":{json.dumps(site[1])},"address":{site[2]},'
                    f'"dimensions":[{",".join(map(str, site[3]))}],"strides":[{",".join(map(str, site[4]))}],'
                    f'"start":{start},"stop":{stop},"count":{count},'
                    f'"first":{{"path":{json.dumps(first_path)},"address":{first_address}}},'
                    f'"last":{{"path":{json.dumps(last_path)},"address":{last_address}}},'
                )
                out.add(
                    "," + head + json_tail,
                    f'<testcase classname="register_range" name={quoteattr(f"{site[1]} [{start}:{stop}]")}>'
                    f'<properties><property name="absolute_address" value="{first_address:#x}"/>'
                    f'<property name="count" value="{count}"/>'
                    f'<property name="field_count" value="{count * field_count}"/>'
                    f'<property name="range" value=\'{_attribute(head)}{xml_tail}',
                )
                seen += count * (1 + field_count)
        return seen

    def _range_outcome(self, group_id: int, offset: int) -> tuple[int, str, str]:
        """Field count, then the JSON and JUnit text shared by every range of one status row."""
        register, *fields = self._register_records(group_id, offset, _PATH, _ADDRESS)
        status, reason = str(register["status"]), str(register["reason"])
        outcome = {
            "status": status,
            "reason": reason,
            "fields": [
                {"name": spec.name, **{k: record[k] for k in ("lsb", "width", "status", "reason", "checks")}}
                for spec, record in zip(self.adapter.groups[group_id].fields, fields, strict=True)
            ],
        }
        json_tail = json.dumps(outcome, separators=(",", ":"))[1:]
        xml_tail = (
            f'{_attribute(json_tail)}\'/><property name="status" value={quoteattr(status)}/></properties>'
        )
        if status in ("skipped", "unchecked"):
            xml_tail += f"<skipped type={quoteattr(status)} message={quoteattr(reason)}/>"
        return len(fields), json_tail, xml_tail + "</testcase>"


DETAILS = ("full", "failures", "summary")
# A register is listed in full when its worst register/check status reaches this.
_LISTED_FROM = {"failures": SKIPPED, "summary": FAILED}
_IRREGULAR = FAILED + 1
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_]*")
_PATH, _ADDRESS, _HEX = "\x00P", "\x00A", "\x00X"
_JSON_PATH, _JSON_ADDRESS = json.dumps(_PATH)[1:-1], json.dumps(_ADDRESS)
_ATTRIBUTE_ENTITIES = {"'": "&apos;", "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"}
_FLUSH = 1024
# Serialized templates (and range outcomes) kept at once; misses beyond it rebuild.
_TEMPLATE_LIMIT = 4096
_SUBTREE_LIMIT = 4096


@dataclass
class _Outcomes:
    template_ids: np.ndarray  # per register (address order); -1 = serialized individually
    representatives: list[tuple[int, int]]  # (group, offset) per template
    peaks: np.ndarray  # worst register/check status per template


@dataclass
class _Plan:
    starts: np.ndarray  # site start positions in site order, plus the total
    positions: np.ndarray  # range start or listed position, in site order
    ends: np.ndarray  # range stop, or -1 for a listed register
    index: np.ndarray  # site-order position -> register index
    template_ids: np.ndarray  # per site-order position
    accounting: dict[str, dict[str, int]]


class _BoundedCache(Generic[_T]):
    """``cache[key]`` builds the value on a miss and keeps the ``limit`` most
    recently used values, so memory stays bounded however many keys exist."""

    def __init__(self, build: Callable[[int], _T], limit: int) -> None:
        self._build, self._limit = build, max(1, limit)
        self._values: OrderedDict[int, _T] = OrderedDict()

    def __getitem__(self, key: int) -> _T:
        values = self._values
        if key in values:
            values.move_to_end(key)
            return values[key]
        value = values[key] = self._build(key)
        if len(values) > self._limit:
            values.popitem(last=False)
        return value

    def __len__(self) -> int:
        return len(self._values)


class _RecordStream:
    """Buffers serialized records and writes them in bulk."""

    def __init__(self, js: TextIO | _GzipReport, xml: TextIO | _GzipReport) -> None:
        self.js, self.xml = js, xml
        self.json_parts: list[str] = []
        self.xml_parts: list[str] = []
        self._first = True

    def add(self, json_text: str, xml_text: str) -> None:
        self.json_parts.append(json_text)
        self.xml_parts.append(xml_text)
        if len(self.json_parts) >= _FLUSH:
            self.flush()

    def flush(self) -> None:
        if not self.json_parts:
            return
        text = "".join(self.json_parts)
        # Every JSON record text starts with its separator; the first has none.
        self.js.write(text[1:] if self._first else text)
        self._first = False
        self.xml.write("".join(self.xml_parts))
        self.json_parts.clear()
        self.xml_parts.clear()


class _GzipReport:
    """Gzip text sink that compresses on a worker thread; zlib releases the GIL,
    so compression overlaps record serialization instead of adding to it."""

    def __init__(self, path: Path) -> None:
        self._file = gzip.GzipFile(path, "wb", compresslevel=6, mtime=0)
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=4)
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._compress, daemon=True)
        self._thread.start()

    def _compress(self) -> None:
        while (data := self._queue.get()) is not None:
            if self._error is None:
                try:
                    self._file.write(data)
                except BaseException as error:  # re-raised by the writing thread
                    self._error = error

    def write(self, text: str) -> None:
        if self._error is not None:
            raise self._error
        self._queue.put(text.encode())

    def __enter__(self) -> _GzipReport:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._queue.put(None)
        self._thread.join()
        self._file.close()
        if self._error is not None:
            raise self._error


def _open_report(path: Path, compress: bool) -> TextIO | _GzipReport:
    return _GzipReport(path) if compress else path.open("w", encoding="utf-8")


def _json_record(record: dict[str, object]) -> str:
    return "," + json.dumps(record, separators=(",", ":"))


def _xml_record(record: dict[str, object], hex_address: str) -> str:
    status, reason = str(record["status"]), str(record["reason"])
    text = (
        f"<testcase classname={quoteattr(str(record['kind']))} name={quoteattr(str(record['path']))}>"
        f'<properties><property name="absolute_address" value="{hex_address}"/>'
        f'<property name="status" value={quoteattr(status)}/></properties>'
    )
    if status == "failed":
        text += f"<failure message={quoteattr(reason)}>{escape(json.dumps(record))}</failure>"
    elif status in ("skipped", "unchecked"):
        text += f"<skipped type={quoteattr(status)} message={quoteattr(reason)}/>"
    return text + "</testcase>"


def _field_counts(adapter: SignoffAdapter) -> np.ndarray:
    return np.array([len(spec.fields) for spec in adapter.groups], dtype=np.int64)


def _attribute(text: str) -> str:
    """Escape text for a single-quoted XML attribute (JSON needs no quote escapes there).

    Unlike quoteattr, the result does not depend on the rest of the value, so
    escaped fragments can be concatenated."""
    return escape(text, _ATTRIBUTE_ENTITIES)


def _template(text: str) -> str:
    """%-template over path ``p`` and address ``a`` from sentinel-serialized text."""
    return (
        text.replace("%", "%%")
        .replace(_JSON_ADDRESS, "%(a)d")
        .replace(_JSON_PATH, "%(p)s")
        .replace(_PATH, "%(p)s")
        .replace(_HEX, "%(a)#x")
    )


def _index_suffixes(dimensions: tuple[int, ...]) -> Iterator[str]:
    for indices in product(*(range(d) for d in dimensions)):
        yield "".join(f"[{i}]" for i in indices)


def _register_chunks(database: RegisterDatabase) -> Iterator[list[tuple[str, int]]]:
    """(path, address) of every register in ``SignoffAdapter.iter_paths`` order.

    Subtrees with at most ``_SUBTREE_LIMIT`` registers are expanded once into
    relative paths and addresses, then reused for every instance of their type.
    """
    cache: dict[int, list[tuple[str, int]] | None] = {}

    def subtree(type_id: int) -> list[tuple[str, int]] | None:
        if type_id in cache:
            return cache[type_id]
        kind = int(database.types[type_id]["kind"])
        flat: list[tuple[str, int]] | None = [("", 0)] if kind == REGISTER else []
        if kind not in (REGISTER, FIELD):
            flat = []
            for edge in database.child_rows(type_id):
                child = subtree(int(edge["type"]))
                dimensions = database.dimensions(edge)
                if child is None or len(flat) + len(child) * math.prod(dimensions) > _SUBTREE_LIMIT:
                    flat = None
                    break
                name, offset, stride = (
                    f".{database.strings[int(edge['name'])]}",
                    int(edge["offset"]),
                    int(edge["stride"]),
                )
                for linear, suffix in enumerate(_index_suffixes(dimensions)):
                    prefix, base = name + suffix, offset + linear * stride
                    flat.extend((prefix + path, base + address) for path, address in child)
        cache[type_id] = flat
        return flat

    def walk(type_id: int, path: str, address: int) -> Iterator[list[tuple[str, int]]]:
        flat = subtree(type_id)
        if flat is not None:
            if flat:
                yield [(path + suffix, address + relative) for suffix, relative in flat]
            return
        for edge in database.child_rows(type_id):
            name, offset, stride = (
                f".{database.strings[int(edge['name'])]}",
                int(edge["offset"]),
                int(edge["stride"]),
            )
            for linear, suffix in enumerate(_index_suffixes(database.dimensions(edge))):
                yield from walk(int(edge["type"]), path + name + suffix, address + offset + linear * stride)

    yield from walk(database.root_type, database.name, database.address)


_Site = tuple[str, str, int, tuple[int, ...], tuple[int, ...]]


def _register_sites(database: RegisterDatabase) -> Iterator[_Site]:
    """Each register declaration path with its array dimensions, in walk order.

    Yields a %-pattern with one ``%d`` per array index, the path with ``[*]`` per
    index, the base address, the dimensions and the per-dimension strides.
    Instances of one site are numbered row-major, matching walk order. Like
    ``_register_chunks``, small subtrees are expanded once per type.
    """
    cache: dict[int, list[_Site] | None] = {}

    def step(edge: np.void) -> _Site:
        name = database.strings[int(edge["name"])]
        sizes, stride = database.dimensions(edge), int(edge["stride"])
        return (
            f".{name.replace('%', '%%')}" + "[%d]" * len(sizes),
            f".{name}" + "[*]" * len(sizes),
            int(edge["offset"]),
            sizes,
            tuple(stride * math.prod(sizes[k + 1 :]) for k in range(len(sizes))),
        )

    def subtree(type_id: int) -> list[_Site] | None:
        if type_id not in cache:
            kind = int(database.types[type_id]["kind"])
            flat: list[_Site] | None = [("", "", 0, (), ())] if kind == REGISTER else []
            if kind not in (REGISTER, FIELD):
                for edge in database.child_rows(type_id):
                    child = subtree(int(edge["type"]))
                    if flat is None or child is None or len(flat) + len(child) > _SUBTREE_LIMIT:
                        flat = None
                        break
                    p, d, a, s, t = step(edge)
                    flat.extend((p + cp, d + cd, a + ca, s + cs, t + ct) for cp, cd, ca, cs, ct in child)
            cache[type_id] = flat
        return cache[type_id]

    def walk(type_id: int, p: str, d: str, a: int, s: tuple[int, ...], t: tuple[int, ...]) -> Iterator[_Site]:
        flat = subtree(type_id)
        if flat is not None:
            for cp, cd, ca, cs, ct in flat:
                yield p + cp, d + cd, a + ca, s + cs, t + ct
            return
        for edge in database.child_rows(type_id):
            ep, ed, ea, es, et = step(edge)
            yield from walk(int(edge["type"]), p + ep, d + ed, a + ea, s + es, t + et)

    yield from walk(
        database.root_type, database.name.replace("%", "%%"), database.name, database.address, (), ()
    )


def _instance(site: _Site, linear: int) -> tuple[str, int]:
    """Path and address of the row-major ``linear``-th instance of a site."""
    pattern, _, address, dimensions, strides = site
    indices = [0] * len(dimensions)
    for k in range(len(dimensions) - 1, -1, -1):
        linear, indices[k] = divmod(linear, dimensions[k])
        address += indices[k] * strides[k]
    return pattern % tuple(indices), address
