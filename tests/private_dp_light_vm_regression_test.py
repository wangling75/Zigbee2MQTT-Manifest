#!/usr/bin/env python3
"""Regression checks for serialized private-DP light VM programs."""

from __future__ import annotations

import json
import os
from pathlib import Path


TARGETS = {
    "WZ5_dim_1",
    "WZ5_cct",
    "WZ5_rgb",
    "WZ5_rgbw",
    "WZ5_rgbcct",
}


def branches(program: list[dict]) -> dict[str, list[dict]]:
    result: dict[str, list[dict]] = {}
    for index, instruction in enumerate(program):
        if instruction.get("opcode") != 0x08:
            continue
        push = program[index + 1]
        if push.get("opcode") != 0x04 or not isinstance(push.get("a"), str):
            raise AssertionError("property dispatch is missing PUSH_STRING")
        end = index + 4
        while end < len(program) and program[end].get("opcode") != 0x40:
            end += 1
        if end >= len(program):
            raise AssertionError("property branch is missing JMP")
        result[push["a"]] = program[index + 4:end]
    return result


def tuya_dps(body: list[dict]) -> list[int]:
    values = []
    for index, instruction in enumerate(body):
        if instruction.get("opcode") != 0x09:
            continue
        if index + 1 >= len(body) or body[index + 1].get("opcode") != 0x01:
            raise AssertionError("TUYA write is missing its DP operand")
        values.append(body[index + 1].get("a"))
    return values


def main() -> int:
    ir_path = Path(os.environ["Z2M_IR"])
    if ir_path.is_dir():
        ir_path /= "z2m_bundle.ndjson"
    found: set[str] = set()
    with ir_path.open(encoding="utf-8") as handle:
        for line in handle:
            record = json.loads(line)
            model = record.get("model")
            if model not in TARGETS:
                continue
            found.add(model)
            program = record.get("toVm") or []
            if not program or any("opcode" not in item for item in program):
                raise AssertionError(f"{model}: serialized VM has an implicit opcode")
            if [item["opcode"] for item in program].count(0) != 1 or \
                    program[-1]["opcode"] != 0:
                raise AssertionError(f"{model}: only the final instruction may be HALT")
            by_property = branches(program)
            if "state" not in by_property or tuya_dps(by_property["state"]) != [1]:
                raise AssertionError(f"{model}: state must use DP1")
            for name in ("brightness", "white_brightness"):
                if name in by_property and tuya_dps(by_property[name]) != [2, 3]:
                    raise AssertionError(f"{model}: {name} must use DP2 mode and DP3 level")
            if "color_temp" in by_property and \
                    tuya_dps(by_property["color_temp"]) != [2, 4]:
                raise AssertionError(f"{model}: color_temp must use DP2 mode and DP4 value")
    missing = TARGETS - found
    if missing:
        raise AssertionError(f"missing private-DP light definitions: {sorted(missing)}")
    print("PASS: private-DP light VM opcodes, state, and DP targets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
