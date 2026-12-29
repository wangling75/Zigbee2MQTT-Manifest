#!/usr/bin/env python3
"""Validate a Z2MB v12 binary bundle and its JSON manifest.

This is intentionally dependency-free so the same checks run locally, in
Docker, and in GitHub Actions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import zlib
from dataclasses import dataclass

MAGIC = b"Z2MB"
FORMAT_VERSION = 12
IR_VERSION = 12
HEADER_SIZE = 128
INDEX_ENTRY_SIZE = 32
FINGERPRINT_CONSTRAINT_SIZE = 56
FINGERPRINT_ENDPOINT_SIZE = 16
SUPPORTED_CAPABILITIES = 0x1FFF
REQUIRED_CAPABILITIES = 0x0100 | 0x0200 | 0x0400 | 0x0800


@dataclass(frozen=True)
class BundleHeader:
    magic: bytes
    version: int
    ir_version: int
    device_count: int
    model_offset: int
    model_count: int
    fingerprint_offset: int
    fingerprint_count: int
    records_offset: int
    strings_offset: int
    total_size: int
    crc: int
    payload_sha256: bytes
    constraints_offset: int
    constraints_count: int
    endpoint_offset: int
    endpoint_count: int
    cluster_offset: int
    cluster_count: int
    white_label_offset: int
    white_label_count: int
    vm_code_offset: int
    vm_code_size: int
    vm_version: int
    capabilities: int
    record_data_size: int
    vm_program_count: int


def _parse_header(raw: bytes) -> BundleHeader:
    if len(raw) < HEADER_SIZE:
        raise ValueError(f"bundle is shorter than {HEADER_SIZE} bytes")
    values = struct.unpack_from("<4sHHIIIIIIIII32sII", raw, 0)
    reserved = struct.unpack_from("<IIIIIIIIIIII", raw, 84)
    vm = struct.unpack_from("<IIHHII", raw, 108)
    return BundleHeader(
        magic=values[0],
        version=values[1],
        ir_version=values[2],
        device_count=values[3],
        model_offset=values[4],
        model_count=values[5],
        fingerprint_offset=values[6],
        fingerprint_count=values[7],
        records_offset=values[8],
        strings_offset=values[9],
        total_size=values[10],
        crc=values[11],
        payload_sha256=values[12],
        constraints_offset=values[13],
        constraints_count=values[14],
        endpoint_offset=reserved[0],
        endpoint_count=reserved[1],
        cluster_offset=reserved[2],
        cluster_count=reserved[3],
        white_label_offset=reserved[4],
        white_label_count=reserved[5],
        vm_code_offset=vm[0],
        vm_code_size=vm[1],
        vm_version=vm[2],
        capabilities=vm[3],
        record_data_size=vm[4],
        vm_program_count=vm[5],
    )


def _validate_v12_expose_steps(raw: bytes, header: BundleHeader) -> None:
    """Validate the v12 parallel value-step table referenced by each record."""
    records = raw[header.records_offset:header.records_offset + header.record_data_size]
    seen: set[int] = set()
    for index in range(header.model_count):
        entry_off = header.model_offset + index * INDEX_ENTRY_SIZE
        record_offset, record_len = struct.unpack_from("<II", raw, entry_off + 8)
        if record_offset in seen:
            continue
        seen.add(record_offset)
        if record_len < 20 + 8 + 20 + 32 + 28 + 16:
            raise ValueError(f"record {record_offset} is shorter than v12 fixed extensions")
        if record_offset + record_len > len(records):
            raise ValueError(f"record {record_offset} extends beyond the records section")
        exposes_offset, exposes_count, step_offset, step_count = struct.unpack_from(
            "<IIII", records, record_offset + 108
        )
        if exposes_count > 512 or step_count > 512:
            raise ValueError(f"record {record_offset} has too many exposes or steps")
        if exposes_count == 0:
            if exposes_offset != 0 or step_offset != 0 or step_count != 0:
                raise ValueError(f"record {record_offset} has stray expose/step metadata")
            continue
        if step_count != exposes_count:
            raise ValueError(f"record {record_offset} step count does not match exposes")
        expose_end = exposes_offset + exposes_count * 40
        step_end = step_offset + step_count * 4
        if exposes_offset == 0 or step_offset != expose_end:
            raise ValueError(f"record {record_offset} step table is not parallel to exposes")
        if expose_end > record_len or step_end > record_len:
            raise ValueError(f"record {record_offset} expose/step table exceeds its record")


def _validate_string_table(raw: bytes, header: BundleHeader) -> set[int]:
    """Walk the length-prefixed string table; return valid offsets.

    Layout (compiler add_string): offset 0 is a single NUL byte meaning
    the empty/unconstrained string, then entries of <uint16 length +
    UTF-8 bytes> tile the rest of the bundle exactly. Any referenced
    offset must land on an entry start (or 0), never mid-string.
    """
    start = header.strings_offset
    if start >= header.total_size:
        raise ValueError("string table is empty or starts beyond the bundle")
    if raw[start] != 0:
        raise ValueError("string table does not start with the empty-string sentinel")
    offsets = {0}
    pos = start + 1
    while pos < header.total_size:
        if pos + 2 > header.total_size:
            raise ValueError(f"string entry at {pos - start} has a truncated length prefix")
        length = struct.unpack_from("<H", raw, pos)[0]
        end = pos + 2 + length
        if end > header.total_size:
            raise ValueError(
                f"string entry at {pos - start} (length {length}) overruns the bundle"
            )
        try:
            raw[pos + 2:end].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"string entry at {pos - start} is not valid UTF-8") from exc
        offsets.add(pos - start)
        pos = end
    if pos != header.total_size:
        raise ValueError("string table does not tile exactly to the end of the bundle")
    return offsets


def _check_string_refs(offsets: set[int], values, label: str) -> None:
    for value in values:
        if value not in offsets:
            raise ValueError(f"{label} references invalid string offset {value}")


def _validate_indexes_and_string_refs(
    raw: bytes, header: BundleHeader, string_offsets: set[int]
) -> None:
    """Index ordering, index/record ranges, and string-offset references.

    Both indexes are binary-searched by the runtime, so entry hashes
    must be non-decreasing (duplicates are retained and marked
    ambiguous). String references are checked wherever the v12 layout
    gives a confident field offset: record headers, declared-model
    tables, semantic/state/endpoint-route/expose tables, fingerprint
    constraints, and white-label rows. The per-record endpoint-name
    uint16 is deliberately not checked: the compiler truncates it to
    65535, so it is not a reliable string offset in current bundles.
    """
    records = raw[header.records_offset:header.records_offset + header.record_data_size]
    unique_records: dict[int, int] = {}
    for label, table_offset, count in (
        ("model index", header.model_offset, header.model_count),
        ("fingerprint index", header.fingerprint_offset, header.fingerprint_count),
    ):
        previous_hash = -1
        for index in range(count):
            entry_off = table_offset + index * INDEX_ENTRY_SIZE
            entry_hash, _sec_hash, record_offset, record_len = struct.unpack_from(
                "<IIII", raw, entry_off
            )
            if entry_hash < previous_hash:
                raise ValueError(
                    f"{label} is not sorted by hash at entry {index} "
                    f"(0x{entry_hash:08X} after 0x{previous_hash:08X})"
                )
            previous_hash = entry_hash
            if record_len == 0 or record_offset + record_len > header.record_data_size:
                raise ValueError(
                    f"{label} entry {index} record span "
                    f"[{record_offset}, +{record_len}) exceeds the records section"
                )
            unique_records.setdefault(record_offset, record_len)
            if label == "fingerprint index":
                extra = struct.unpack_from("<Q", raw, entry_off + 24)[0]
                if extra >= header.constraints_count:
                    raise ValueError(
                        f"fingerprint index entry {index} constraint index "
                        f"{extra} out of range ({header.constraints_count})"
                    )
                constraint_record = struct.unpack_from(
                    "<I", raw,
                    header.constraints_offset + extra * FINGERPRINT_CONSTRAINT_SIZE + 4,
                )[0]
                if constraint_record != record_offset:
                    raise ValueError(
                        f"fingerprint index entry {index} and its constraint "
                        f"{extra} disagree on the record offset"
                    )

    # Fingerprint constraints (56 bytes, compiler pack layout):
    # date/sw string offsets at 8/12, ieee at 37, endpoint table
    # index/count at 41/45, manufacturer/model strings at 48/52.
    for index in range(header.constraints_count):
        base = header.constraints_offset + index * FINGERPRINT_CONSTRAINT_SIZE
        _check_string_refs(
            string_offsets,
            (struct.unpack_from("<I", raw, base + pos)[0]
             for pos in (8, 12, 37, 48, 52)),
            f"fingerprint constraint {index}",
        )
        endpoint_idx = struct.unpack_from("<I", raw, base + 41)[0]
        if endpoint_idx + raw[base + 45] > header.endpoint_count:
            raise ValueError(f"fingerprint constraint {index} endpoint range overflows")

    # White-label rows (64 bytes): eight string offsets at 8..36,
    # endpoint table index at 40, endpoint count at 59.
    for index in range(header.white_label_count):
        base = header.white_label_offset + index * 64
        _check_string_refs(
            string_offsets,
            (struct.unpack_from("<I", raw, base + pos)[0]
             for pos in (8, 12, 16, 20, 24, 28, 32, 36)),
            f"white-label row {index}",
        )
        endpoint_idx = struct.unpack_from("<I", raw, base + 40)[0]
        if endpoint_idx + raw[base + 59] > header.endpoint_count:
            raise ValueError(f"white-label row {index} endpoint range overflows")

    # Fingerprint endpoint constraints reference the flat cluster table.
    for index in range(header.endpoint_count):
        input_off, input_count, output_off, output_count = struct.unpack_from(
            "<HHHH", raw, header.endpoint_offset + index * FINGERPRINT_ENDPOINT_SIZE
        )
        if (input_off + input_count > header.cluster_count or
                output_off + output_count > header.cluster_count):
            raise ValueError(f"endpoint constraint {index} cluster range overflows")

    for record_offset, record_len in unique_records.items():
        if record_len < 124:  # fixed v8..v12 extensions, see expose check
            raise ValueError(f"record {record_offset} is shorter than v12 fixed extensions")
        _check_string_refs(
            string_offsets,
            struct.unpack_from("<III", records, record_offset),
            f"record {record_offset} header",
        )
        declared_offset, declared_count = struct.unpack_from(
            "<II", records, record_offset + 20
        )
        tables = [
            # (label, record-local offset, count, entry size, string positions)
            ("declared-model", declared_offset, declared_count, 4, (0,)),
        ]
        semantic_offset, semantic_count, state_offset, state_count, \
            route_offset, route_count = struct.unpack_from(
                "<IIIIII", records, record_offset + 80
            )
        tables += [
            ("semantic", semantic_offset, semantic_count, 32, (8, 28)),
            ("state-route", state_offset, state_count, 12, (0,)),
            ("endpoint-route", route_offset, route_count, 8, (0,)),
        ]
        exposes_offset, exposes_count = struct.unpack_from(
            "<II", records, record_offset + 108
        )
        tables.append(
            ("expose", exposes_offset, exposes_count, 40, (0, 4, 8, 12, 16, 20, 36))
        )
        for label, table_offset, count, entry_size, positions in tables:
            if count == 0:
                continue
            if table_offset == 0 or table_offset + count * entry_size > record_len:
                raise ValueError(
                    f"record {record_offset} {label} table "
                    f"[{table_offset}, +{count * entry_size}) exceeds its record"
                )
            _check_string_refs(
                string_offsets,
                (struct.unpack_from(
                    "<I", records,
                    record_offset + table_offset + entry * entry_size + pos,
                )[0]
                 for entry in range(count) for pos in positions),
                f"record {record_offset} {label} table",
            )


def _validate_crc_field(raw: bytes, header: BundleHeader) -> str:
    """CRC32 header field: 0 means unset (the compiler writes 0 today).

    A non-zero value must be the CRC32 of the payload after the header
    (the same span the embedded SHA-256 covers) or of the whole file
    with the CRC field zeroed; anything else is a corrupt/foreign value
    rather than a checksum this validator can trust.
    """
    if header.crc == 0:
        return "unset"
    payload_crc = zlib.crc32(raw[HEADER_SIZE:]) & 0xFFFFFFFF
    # CRC field is the uint32 at header offset 40, before the SHA-256.
    zeroed = raw[:40] + b"\x00\x00\x00\x00" + raw[44:]
    whole_crc = zlib.crc32(zeroed) & 0xFFFFFFFF
    if header.crc not in (payload_crc, whole_crc):
        raise ValueError(
            f"CRC32 field 0x{header.crc:08X} matches neither payload CRC32 "
            f"0x{payload_crc:08X} nor whole-file CRC32 0x{whole_crc:08X}"
        )
    return "payload" if header.crc == payload_crc else "whole-file"


def validate_bundle(bundle_path: str, manifest_path: str | None = None) -> dict:
    with open(bundle_path, "rb") as handle:
        raw = handle.read()
    header = _parse_header(raw)

    if header.magic != MAGIC:
        raise ValueError(f"invalid magic: {header.magic!r}")
    if (header.version, header.ir_version) != (FORMAT_VERSION, IR_VERSION):
        raise ValueError(
            f"unsupported bundle version: {header.version}/{header.ir_version}"
        )
    if header.total_size != len(raw):
        raise ValueError(
            f"declared size {header.total_size} does not match file size {len(raw)}"
        )
    if header.model_offset != HEADER_SIZE:
        raise ValueError(f"model table starts at {header.model_offset}, expected {HEADER_SIZE}")
    if header.device_count == 0 or header.model_count == 0 or header.fingerprint_count == 0:
        raise ValueError("bundle has an empty device/model/fingerprint table")

    expected_fingerprint = (
        header.model_offset + header.model_count * INDEX_ENTRY_SIZE
    )
    expected_endpoint = (
        header.fingerprint_offset + header.fingerprint_count * INDEX_ENTRY_SIZE
    )
    expected_cluster = expected_endpoint + header.endpoint_count * FINGERPRINT_ENDPOINT_SIZE
    expected_white_label = expected_cluster + header.cluster_count * 2
    expected_constraints = (
        expected_white_label + header.white_label_count * 64
    )
    expected_records = (
        expected_constraints
        + header.constraints_count * FINGERPRINT_CONSTRAINT_SIZE
    )
    expected_vm_code = header.records_offset + header.record_data_size
    expected_strings = header.vm_code_offset + header.vm_code_size

    if header.fingerprint_offset != expected_fingerprint:
        raise ValueError("model-index/fingerprint-index boundary mismatch")
    if header.endpoint_offset != expected_endpoint:
        raise ValueError("fingerprint-index/endpoint boundary mismatch")
    if header.cluster_offset != expected_cluster:
        raise ValueError("endpoint/cluster boundary mismatch")
    if header.white_label_offset != expected_white_label:
        raise ValueError("cluster/white-label boundary mismatch")
    if header.constraints_offset != expected_constraints:
        raise ValueError("white-label/constraint boundary mismatch")
    if header.records_offset != expected_records:
        raise ValueError("constraint/record boundary mismatch")
    if header.vm_code_offset != expected_vm_code:
        raise ValueError("record/VM-code boundary mismatch")
    if header.strings_offset != expected_strings:
        raise ValueError("VM-code/string boundary mismatch")
    if header.strings_offset > header.total_size:
        raise ValueError("string table extends beyond the bundle")
    if header.capabilities & 0x1000:
        records = raw[header.records_offset:header.records_offset + header.record_data_size]
        seen: set[int] = set()
        for index in range(header.model_count):
            entry_off = header.model_offset + index * INDEX_ENTRY_SIZE
            record_offset, record_len = struct.unpack_from("<II", raw, entry_off + 8)
            if record_offset in seen:
                continue
            seen.add(record_offset)
            if record_len < 20:
                raise ValueError(f"record {record_offset} is shorter than its header")
            fz_count = records[record_offset + 14]
            tz_count = records[record_offset + 15]
            dp_count = records[record_offset + 16]
            ep_count = records[record_offset + 17]
            reporting_count = records[record_offset + 19]
            if reporting_count == 0:
                continue
            exposes_offset, exposes_count, step_offset, step_count = struct.unpack_from(
                "<IIII", records, record_offset + 108
            )
            # v11/v12 variable tables use record-local offsets. Keep the
            # comparison in that coordinate space.
            record_local_end = max(
                exposes_offset + exposes_count * 40,
                step_offset + step_count * 4,
            )
            # v12 variable tables are followed by the declared-model
            # table and, for multi-endpoint definitions, the optional
            # multi-endpoint metadata/skip table. Both are record-local
            # offsets, so include them before locating reporting rows.
            declared_offset, declared_count = struct.unpack_from(
                "<II", records, record_offset + 20
            )
            if declared_offset == 0 and declared_count != 0:
                raise ValueError(f"record {record_offset} has a missing declared-model table")
            declared_end = declared_offset + declared_count * 4
            if declared_end > record_len:
                raise ValueError(f"record {record_offset} declared-model table overflows")
            record_local_end = max(record_local_end, declared_end)
            # Multi-endpoint metadata is optional and was not always
            # reflected in the v9 flag bit. Detect the self-describing
            # header structurally: skip_offset points immediately after
            # the 8-byte metadata block in records-section coordinates.
            metadata_pos = record_offset + declared_end
            if metadata_pos + 8 <= record_offset + record_len:
                skip_offset, skip_count = struct.unpack_from(
                    "<IH", records, metadata_pos
                )
                skip_end = skip_offset + skip_count * 4
                if (skip_offset == metadata_pos + 8 and skip_count <= 256 and
                        skip_end <= len(records)):
                    record_local_end = max(record_local_end, skip_end - record_offset)
            reporting_offset = (
                record_local_end + ep_count * 4 + fz_count * 20 +
                tz_count * 20 + dp_count * 20
            )
            if reporting_offset + reporting_count * 14 > record_len:
                raise ValueError(f"record {record_offset} extended reporting table overflows")
            for rep_index in range(reporting_count):
                rep_abs = record_offset + reporting_offset + rep_index * 14
                cluster_id, attr_id, min_interval, max_interval, data_type, endpoint, _change = struct.unpack_from(
                    "<HHHHBBI", records, rep_abs
                )
                if cluster_id == 0 or data_type == 0:
                    raise ValueError(
                        f"record {record_offset} has an empty extended reporting row "
                        f"(rep={rep_index} abs={rep_abs} raw="
                        f"{records[rep_abs:rep_abs + 14].hex()})"
                    )
                if endpoint > 240:
                    raise ValueError(f"record {record_offset} has an invalid reporting endpoint")
    if header.constraints_count < header.fingerprint_count:
        raise ValueError("fingerprint constraint table is incomplete")
    if header.record_data_size == 0 or header.vm_program_count > 65535:
        raise ValueError("invalid record/VM program metadata")
    if header.capabilities & 0x1000 and header.version < FORMAT_VERSION:
        raise ValueError("extended reporting requires a v12 bundle")
    if header.vm_code_size % 12 != 0:
        raise ValueError("VM code size is not aligned to 12-byte instructions")
    if header.vm_version != 1:
        raise ValueError(f"unsupported VM version: {header.vm_version}")
    _validate_v12_expose_steps(raw, header)
    if header.capabilities & ~SUPPORTED_CAPABILITIES:
        raise ValueError(
            f"bundle requires unsupported capability bits: "
            f"0x{header.capabilities & ~SUPPORTED_CAPABILITIES:04X}"
        )
    if (header.capabilities & REQUIRED_CAPABILITIES) != REQUIRED_CAPABILITIES:
        raise ValueError(
            f"bundle lacks required capability bits 0x0100/0x0200/0x0400/0x0800: "
            f"0x{header.capabilities:04X}"
        )

    string_offsets = _validate_string_table(raw, header)
    _validate_indexes_and_string_refs(raw, header, string_offsets)
    crc_status = _validate_crc_field(raw, header)

    payload_hash = hashlib.sha256(raw[HEADER_SIZE:]).digest()
    if payload_hash != header.payload_sha256:
        raise ValueError("embedded payload SHA-256 does not match")

    result = {
        "bundle": os.path.basename(bundle_path),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "device_count": header.device_count,
        "model_index_count": header.model_count,
        "fingerprint_index_count": header.fingerprint_count,
        "fingerprint_constraint_count": header.constraints_count,
        "fingerprint_endpoint_count": header.endpoint_count,
        "fingerprint_cluster_count": header.cluster_count,
        "white_label_count": header.white_label_count,
        "vm_version": header.vm_version,
        "vm_program_count": header.vm_program_count,
        "vm_code_size": header.vm_code_size,
        "required_capability_mask": header.capabilities,
        "string_table_entries": len(string_offsets) - 1,
        "crc32_field": header.crc,
        "crc32_status": crc_status,
    }

    if manifest_path:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        if manifest.get("format") != "z2m-binary-bundle-v12":
            raise ValueError(f"unexpected manifest format: {manifest.get('format')!r}")
        expected = {
            "bytes": len(raw),
            "sha256": result["sha256"],
            "device_count": header.device_count,
            "model_index_count": header.model_count,
            "fingerprint_index_count": header.fingerprint_count,
            "fingerprint_constraint_count": header.constraints_count,
        }
        for key, value in expected.items():
            if manifest.get(key) != value:
                raise ValueError(
                    f"manifest {key}={manifest.get(key)!r}, bundle has {value!r}"
                )
        if manifest.get("ir_version") != IR_VERSION:
            raise ValueError(
                f"manifest ir_version={manifest.get('ir_version')!r}, expected {IR_VERSION}"
            )
        result["manifest"] = os.path.basename(manifest_path)
        result["manifest_sha256"] = hashlib.sha256(
            json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", nargs="?", default="dist/z2m_bundle.bin")
    parser.add_argument("manifest", nargs="?", default="dist/z2m_manifest.json")
    parser.add_argument("--expect-sha256")
    parser.add_argument("--expect-size", type=int)
    parser.add_argument("--expect-devices", type=int)
    args = parser.parse_args()

    try:
        result = validate_bundle(args.bundle, args.manifest)
        if args.expect_sha256 and result["sha256"] != args.expect_sha256:
            raise ValueError(
                f"SHA-256 mismatch: {result['sha256']} != {args.expect_sha256}"
            )
        if args.expect_size is not None and result["bytes"] != args.expect_size:
            raise ValueError(f"size mismatch: {result['bytes']} != {args.expect_size}")
        if args.expect_devices is not None and result["device_count"] != args.expect_devices:
            raise ValueError(
                f"device count mismatch: {result['device_count']} != {args.expect_devices}"
            )
    except (OSError, ValueError, struct.error) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, sort_keys=True))
    print("PASS: Z2MB v12 layout, capabilities, VM metadata, string table, "
          "index ordering, CRC field, and manifest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
