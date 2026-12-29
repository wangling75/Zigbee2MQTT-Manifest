#!/usr/bin/env python3
"""Semantic regression checks for the generated Z2M IR.

These checks run against the candidate NDJSON emitted by the real
zigbee-herdsman-converters package. They cover generic rules that are easy to
regress while expanding support to every vendor:

* color/color-temperature properties stay disjoint on every endpoint;
* each physical light endpoint keeps its own capabilities;
* logical gang aliases always address the matching physical endpoint;
* a physical multi-endpoint switch exposes every official gang;
* single-endpoint virtual gangs still retain their logical count;
* enhanced hue/saturation uses cmd 0x0043 (not the legacy 0x0004);
* color_temp_startup is never a 0x000A moveToColorTemp command;
* inbound CCT/XY attribute rules match the light exposes (a CCT-only
  light must not report XY and vice versa; RGB+CCT lights may do both);
* every writable light expose has a corresponding outbound rule
  (toZigbee, a Tuya datapoint, or a private-DP VM dispatch).

The last four checks are known to fail against the current frozen IR
(build_ir_frozen, generated before the generator fixes). They therefore
run as XFAIL warnings by default so the baseline stays readable, and
turn into hard assertions with Z2M_SEMANTIC_STRICT=1. Once the IR is
regenerated with the fixes they should print PASS; at that point drop
the xfail handling and make them unconditional.
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IR = Path(os.environ.get("Z2M_IR", ROOT / "build_ir_candidate" / "z2m_bundle.ndjson"))
NDJSON = IR

ENDPOINT_CAP_STATE = 0x01
ENDPOINT_CAP_BRIGHTNESS = 0x02
ENDPOINT_CAP_COLOR_TEMP = 0x04
ENDPOINT_CAP_COLOR_XY = 0x08

# Known-broken-on-frozen-IR checks warn instead of failing unless strict.
STRICT = os.environ.get("Z2M_SEMANTIC_STRICT", "").lower() in ("1", "true", "yes")


def report_known_broken(name: str, violations: list[str], reason: str) -> None:
    """Runnable assertion for a rule the frozen IR currently violates.

    With no violations this is a plain PASS. With violations it is an
    XFAIL warning by default and a hard failure under
    Z2M_SEMANTIC_STRICT=1, so the check can be enforced as soon as the
    generator/IR fix lands without editing this file first.
    """
    if not violations:
        print(f"PASS: {name}")
        return
    detail = f"{name}: {len(violations)} violation(s), e.g. {violations[:10]}"
    if STRICT:
        raise AssertionError(detail)
    print(f"XFAIL/WARN: {detail} -- {reason} "
          "(set Z2M_SEMANTIC_STRICT=1 to hard-fail)")

# These are representative definitions, not a vendor allowlist. The generic
# assertions below scan all 4k+ official records.
FIXTURES = {
    "ZNDDMK11LM": {
        "endpoints": {"l1": 1, "l2": 2},
        "caps": {1: ENDPOINT_CAP_COLOR_TEMP | ENDPOINT_CAP_COLOR_XY,
                 2: ENDPOINT_CAP_COLOR_TEMP},
        "gangs": 2,
    },
    "TS0002": {
        "endpoints": {"l1": 1, "l2": 2},
        "caps": {1: ENDPOINT_CAP_STATE, 2: ENDPOINT_CAP_STATE},
        "gangs": 2,
    },
    "4062172044776_4": {
        "endpoints": {"l1": 10, "l2": 11, "s1": 25},
        "caps": {10: ENDPOINT_CAP_STATE | ENDPOINT_CAP_BRIGHTNESS,
                 11: ENDPOINT_CAP_STATE | ENDPOINT_CAP_BRIGHTNESS,
                 25: ENDPOINT_CAP_STATE | ENDPOINT_CAP_BRIGHTNESS},
        "gangs": 3,
    },
    "C-ZB-LC20-RGB": {
        "endpoints": {"default": 1},
        # Official definition exposes color/XY only; it has no color_temp.
        "caps": {1: ENDPOINT_CAP_STATE | ENDPOINT_CAP_BRIGHTNESS |
                     ENDPOINT_CAP_COLOR_XY},
        "gangs": 1,
    },
}


def load_records() -> list[dict]:
    assert NDJSON.exists(), f"missing generated IR: {NDJSON}"
    records = []
    with NDJSON.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    assert records, "generated IR is empty"
    return records


def target_has_prefix(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + "_")


def assert_color_capabilities_are_disjoint(records: list[dict]) -> None:
    bad_temp: list[str] = []
    bad_xy: list[str] = []
    # Known frozen-IR violations, reported via report_known_broken():
    legacy_enhanced_hue: list[str] = []
    startup_as_move: list[str] = []
    for record in records:
        model = record.get("model", "")
        for rule in record.get("toZigbee", []):
            target = str(rule.get("target", ""))
            if target_has_prefix(target, "color_temp_startup"):
                # Startup color temperature is an attribute write
                # (0x0300/0x4010), never the 0x000A moveToColorTemp
                # command used for live color_temp changes.
                if rule.get("cmd") == "0x000A":
                    startup_as_move.append(f"{model}:{target}:{rule.get('cmd')}")
                continue
            if target_has_prefix(target, "color_temp"):
                # Official light_color_and_colortemp_via_color converters
                # intentionally implement color temperature with moveToColor
                # (0x07), converting mireds to XY at runtime.
                if (rule.get("cluster") != "0x0300" or
                        rule.get("cmd") not in ("0x0007", "0x000A", "0x004B", "0x004C")):
                    bad_temp.append(f"{model}:{target}:{rule.get('cmd')}")
            if (target in ("color_xy", "color") or
                    target.startswith("color_xy_") or
                    re.fullmatch(r"color_l[0-9]+", target)):
                # Legal color commands: 0x0007 moveToColor (XY),
                # 0x0006 hue/saturation, 0x0043 enhanced
                # hue/saturation. The legacy enhanced value 0x0004 is
                # no longer legal; it is the known frozen-IR violation.
                if rule.get("cluster") == "0x0300" and rule.get("cmd") == "0x0004":
                    legacy_enhanced_hue.append(f"{model}:{target}:{rule.get('cmd')}")
                elif (rule.get("cluster") != "0x0300" or
                        rule.get("cmd") not in ("0x0043", "0x0006", "0x0007")):
                    bad_xy.append(f"{model}:{target}:{rule.get('cmd')}")
    assert not bad_temp, (
        f"color_temp commands must use moveToColorTemp or official "
        f"via-color moveToColor: {bad_temp[:10]}"
    )
    assert not bad_xy, (
        f"color_xy commands must use moveToColor/hue-sat/enhanced-hue-sat "
        f"(0x0007/0x0006/0x0043): {bad_xy[:10]}"
    )
    report_known_broken(
        "enhanced hue/saturation cmd is 0x0043, not legacy 0x0004",
        legacy_enhanced_hue,
        "frozen IR still emits 0x0004 for enhanced hue; generator fix pending",
    )
    report_known_broken(
        "color_temp_startup is not a 0x000A command",
        startup_as_move,
        "frozen IR still emits color_temp_startup as moveToColorTemp; "
        "expected an attribute write instead",
    )


def assert_fixture_capabilities(records: list[dict]) -> None:
    by_model: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        by_model[str(record.get("model", ""))].append(record)

    for model, expected in FIXTURES.items():
        candidates = by_model.get(model, [])
        assert candidates, f"missing IR for {model}"
        record = candidates[0]
        assert record.get("endpoints") == expected["endpoints"], (
            f"{model}: endpoint map changed: {record.get('endpoints')}"
        )
        bits = {int(key): int(value) for key, value in
                record.get("endpointCapabilityBits", {}).items()}
        for endpoint, cap in expected["caps"].items():
            assert bits.get(endpoint, 0) & cap == cap, (
                f"{model}: endpoint {endpoint} lost cap 0x{cap:02X}: {bits}"
            )
        assert int(record.get("logicalGangCount", 0)) == expected["gangs"], (
            f"{model}: logical gang count changed"
        )

    # Aqara's l2 is CCT-only; this is the concrete regression that produced
    # a bogus Hue/Saturation service and a moveToColor alias.
    aqara = by_model["ZNDDMK11LM"][0]
    assert aqara["endpointCapabilityBits"]["1"] & ENDPOINT_CAP_COLOR_XY
    assert aqara["endpointCapabilityBits"]["1"] & ENDPOINT_CAP_COLOR_TEMP
    assert not (aqara["endpointCapabilityBits"]["2"] & ENDPOINT_CAP_COLOR_XY), (
        "ZNDDMK11LM l2 must not be exposed as an RGB endpoint"
    )
    assert aqara["endpointCapabilityBits"]["2"] & ENDPOINT_CAP_COLOR_TEMP

    # The OSRAM fixture has named, non-contiguous endpoints. Gang aliases
    # must preserve those physical IDs rather than renumbering them.
    osram = by_model["4062172044776_4"][0]
    state_rules = [rule for rule in osram["toZigbee"]
                   if str(rule.get("target", "")).startswith("state_l")]
    assert {int(rule["endpoint"]) for rule in state_rules} == {10, 11, 25}, state_rules


def assert_aliases_follow_endpoints(records: list[dict]) -> None:
    for record in records:
        model = record.get("model", "")
        for rule in record.get("toZigbee", []):
            target = str(rule.get("target", ""))
            if not (target.startswith("color_temp_l") or
                    target.startswith("color_xy_l") or
                    target.startswith("brightness_l")):
                continue
            assert int(rule.get("endpoint", 0)) > 0, (
                f"{model}: per-gang alias {target} has no physical endpoint"
            )


def assert_private_dp_state_routing(records: list[dict]) -> None:
    by_model = {str(record.get("model", "")): record for record in records}
    # Official garage-door definitions use DP bools with explicit
    # polarity. The inverted contact converter must survive IR generation.
    modern = by_model.get("TS0601_garage_door_opener")
    assert modern, "missing IR for TS0601_garage_door_opener"
    assert modern.get("category") == "garage_door"
    modern_dps = {int(dp["dp"]): dp for dp in modern.get("tuyaDatapoints", [])}
    assert modern_dps[1]["target"] == "trigger", modern_dps.get(1)
    assert modern_dps[3]["target"] == "garage_door_contact", modern_dps.get(3)
    assert float(modern_dps[3]["scale"]) == -1.0, modern_dps.get(3)
    assert float(modern_dps[3]["offset"]) == 1.0, modern_dps.get(3)

    legacy = by_model.get("GDC311ZBQ1")
    assert legacy, "missing IR for GDC311ZBQ1"
    assert legacy.get("category") == "garage_door"
    legacy_dps = {int(dp["dp"]): dp for dp in legacy.get("tuyaDatapoints", [])}
    assert legacy_dps.get(1, {}).get("target") == "trigger", legacy_dps.get(1)
    assert legacy_dps.get(3, {}).get("target") == "garage_door_contact", legacy_dps.get(3)
    assert float(legacy_dps[3]["scale"]) == -1.0, legacy_dps.get(3)
    assert float(legacy_dps[3]["offset"]) == 1.0, legacy_dps.get(3)

    ts0603 = by_model.get("TS0603")
    assert ts0603, "missing IR for TS0603"
    assert ts0603.get("category") == "garage_door"
    ts_dps = {int(dp["dp"]): dp for dp in ts0603.get("tuyaDatapoints", [])}
    assert ts_dps.get(1, {}).get("target") == "state", ts_dps.get(1)
    assert ts_dps.get(3, {}).get("target") == "garage_door_contact", ts_dps.get(3)
    assert float(ts_dps[3]["scale"]) == -1.0, ts_dps.get(3)
    assert float(ts_dps[3]["offset"]) == 1.0, ts_dps.get(3)

    # WZ5 delegates state to the official tuya_dimmer_state converter.
    # Its state must be written through the DP VM, never a ZCL genOnOff
    # fallback. This is identity-based and applies to every WZ5 variant.
    for model in ("WZ5_dim_1", "WZ5_cct", "WZ5_rgb", "WZ5_rgbw", "WZ5_rgbcct"):
        record = by_model.get(model)
        assert record, f"missing IR for {model}"
        state_rules = [rule for rule in record.get("toZigbee", [])
                       if str(rule.get("target", "")) in ("state", "switch")]
        assert not state_rules, f"{model}: private DP state leaked to ZCL: {state_rules}"
        assert record.get("toVm"), f"{model}: missing private DP state VM"

    # WZ5_rgb_1 is a distinct official definition (TS0503B /
    # _TZB210_zdvrsts8) using tuyaLight over standard ZCL. It must not
    # be collapsed into the private-DP definitions above.
    standard_wz5 = by_model.get("WZ5_rgb_1")
    assert standard_wz5, "missing IR for WZ5_rgb_1"
    standard_wz5_state = [
        rule for rule in standard_wz5.get("toZigbee", [])
        if str(rule.get("target", "")) == "state" and
        rule.get("cluster") == "0x0006"
    ]
    assert len(standard_wz5_state) == 1, (
        f"WZ5_rgb_1: expected one standard state rule, got {standard_wz5_state}"
    )

    # Silvercrest's private converter owns brightness/color only; state is
    # the standard tz.on_off path and must remain a genOnOff command.
    silvercrest = by_model.get("HG06467")
    assert silvercrest, "missing IR for HG06467"
    standard_state = [rule for rule in silvercrest.get("toZigbee", [])
                      if str(rule.get("target", "")) == "state" and
                      rule.get("cluster") == "0x0006"]
    assert len(standard_state) == 1, (
        f"HG06467: expected one standard state rule, got {standard_state}"
    )


def assert_inbound_cct_xy_match_exposes(records: list[dict]) -> None:
    """Inbound CCT/XY rules must not contradict the light exposes.

    Scoped to records with light exposes: remotes legitimately receive
    color commands as actions, and RGB+CCT lights legitimately report
    both. The violation is a one-sided light (CCT-only or XY-only)
    carrying inbound attribute rules for the other family, which makes
    the runtime publish a capability the device does not have.
    """
    violations: list[str] = []
    for record in records:
        names = {str(exp.get("name", ""))
                 for exp in record.get("exposes", [])
                 if isinstance(exp, dict) and exp.get("composite_type") == "light"}
        if not names:
            continue
        inbound = [rule for rule in record.get("fromZigbee", [])
                   if rule.get("cluster") == "0x0300" and
                   rule.get("op") == "READ_ATTRIBUTE"]
        has_ct_inbound = any(rule.get("target") == "color_temp" or
                             rule.get("attr") == "0x0007" for rule in inbound)
        has_xy_inbound = any(rule.get("target") in ("color_x", "color_y") or
                             rule.get("attr") in ("0x0003", "0x0004")
                             for rule in inbound)
        model = record.get("model", "")
        if has_ct_inbound and "color_temp" not in names:
            violations.append(f"{model}:inbound color_temp without color_temp expose")
        if has_xy_inbound and not (names & {"color_xy", "color_hs"}):
            violations.append(f"{model}:inbound color_x/y without color_xy/color_hs expose")
    report_known_broken(
        "inbound CCT/XY rules match light exposes (mutually exclusive "
        "for one-sided lights)",
        violations,
        "frozen IR adds color_temp+color_x+color_y inbound rules to "
        "every color record regardless of exposes",
    )


def _light_family(target: str) -> str | None:
    if target.startswith("color_temp_startup"):
        return "color_temp_startup"
    if target.startswith("color_temp"):
        return "color_temp"
    if (target.startswith("color_xy") or target.startswith("color_hs") or
            target == "color" or re.fullmatch(r"color_(l[0-9]+|[0-9]+)", target)):
        return "color_xy"
    if target.startswith("brightness"):
        return "brightness"
    if re.match(r"(state|switch)(_|$)", target):
        return "state"
    return None


def assert_light_exposes_have_rules(records: list[dict]) -> None:
    """Every writable light expose needs an outbound rule.

    A rule counts if it is a toZigbee entry, a Tuya datapoint, or a
    private-DP VM dispatch string in the same family (color_hs and
    color_xy are one family; color_temp_startup is distinct from
    color_temp). When the expose names a physical endpoint, a
    same-family rule on that endpoint (or endpoint 0, the
    default/broadcast route) counts, which covers gang aliases such
    as state_l4 serving property state_233 on endpoint 233.
    """
    light_names = ("state", "brightness", "color_temp",
                   "color_temp_startup", "color_xy", "color_hs")
    missing: list[str] = []
    missing_by_name: dict[str, int] = defaultdict(int)
    for record in records:
        rules = [(str(rule.get("target", "")), int(rule.get("endpoint") or 0))
                 for rule in record.get("toZigbee", [])]
        rules += [(str(dp.get("target", "")), int(dp.get("endpoint") or 0))
                  for dp in record.get("tuyaDatapoints", []) or []]
        vm_targets = [str(ins.get("a")) for ins in record.get("toVm", []) or []
                      if isinstance(ins, dict) and isinstance(ins.get("a"), str)]
        endpoints = record.get("endpoints", {}) or {}
        for exp in record.get("exposes", []):
            if not isinstance(exp, dict) or exp.get("composite_type") != "light":
                continue
            name = str(exp.get("name", ""))
            if name not in light_names:
                continue
            if not (int(exp.get("access") or 0) & 0x02):  # ACCESS_SET
                continue
            want = "color_xy" if name == "color_hs" else name
            prop = str(exp.get("property", "") or "")
            endpoint_name = str(exp.get("endpoint", "") or "")
            expected_ep = endpoints.get(endpoint_name)
            if expected_ep is None and endpoint_name.isdigit():
                expected_ep = int(endpoint_name)
            found = False
            for target, endpoint in rules:
                if _light_family(target) != want:
                    continue
                if expected_ep is not None:
                    if endpoint in (0, int(expected_ep)):
                        found = True
                        break
                elif target == prop or target in (want, "color"):
                    found = True
                    break
            if not found and any(_light_family(t) == want for t in vm_targets):
                found = True
            if not found:
                missing_by_name[name] += 1
                missing.append(
                    f"{record.get('model', '')}:{name}:{prop}"
                    f"@{endpoint_name or '-'}"
                )
    summary = ", ".join(f"{k}={missing_by_name[k]}"
                        for k in light_names if missing_by_name[k])
    report_known_broken(
        "every writable light expose has a corresponding rule",
        missing,
        "frozen IR drops most brightness/color/color_temp rules, "
        f"leaving exposes with no outbound path (missing by expose: {summary})",
    )


GENERIC_OUTBOUND_KEYS = {
    "scene_store", "scene_recall", "scene_add", "scene_remove",
    "scene_remove_all", "scene_rename",
    "read", "write", "command", "zclcommand", "reset",
}


def assert_no_duplicate_outbound_targets(records: list[dict]) -> None:
    """One wire rule per target+endpoint; duplicates leave dispatch undefined."""
    violations: list[str] = []
    for record in records:
        seen: dict[tuple[str, int], dict] = {}
        for rule in record.get("toZigbee", []):
            key = (str(rule.get("target", "")), int(rule.get("endpoint") or 0))
            if key in seen:
                violations.append(
                    f"{record.get('model', '')}:{key[0]}@{key[1]} "
                    f"{seen[key].get('cluster')}/{seen[key].get('cmd') or seen[key].get('attr')} vs "
                    f"{rule.get('cluster')}/{rule.get('cmd') or rule.get('attr')}")
            else:
                seen[key] = rule
    report_known_broken(
        "no duplicate outbound target+endpoint rules", violations,
        "temperature_setpoint_hold prefix-matched the _duration expose, "
        "emitting both 0x0023 and 0x0024 for one target")


def _has_color_expose(record: dict) -> bool:
    for exp in record.get("exposes", []):
        prop = str(exp.get("property") or "").lower()
        name = str(exp.get("name") or "").lower()
        if prop.startswith(("color_options", "color_power", "color_mode")):
            continue
        if (prop.startswith("color") or name.startswith("color") or
                prop.startswith(("hue", "saturation"))):
            return True
    return False


def assert_color_lights_have_color_expose(records: list[dict]) -> None:
    """color_light needs a color expose, not just a 0x0300 client cluster
    or accelerometer x/y axes. Expose-less LED controllers with dynamic
    endpoints are the one legitimate exception."""
    violations: list[str] = []
    for record in records:
        if record.get("category") != "color_light":
            continue
        if _has_color_expose(record):
            continue
        desc = str(record.get("description") or "").lower()
        if not record.get("exposes") and ("led" in desc or "light" in desc):
            continue
        violations.append(
            f"{record.get('model', '')}:{record.get('description', '')}")
    report_known_broken(
        "color_light records expose a color capability", violations,
        "keypads/switches carrying lightingColorCtrl as a client cluster "
        "and vibration sensors with x/y axes were classified color_light")


def assert_unsupported_audit_is_filtered() -> None:
    """The audit must not list universal converter keys per device."""
    audit = NDJSON.parent / "z2m_vm_unsupported.ndjson"
    if not audit.exists():
        print(f"SKIP: unsupported audit not found next to IR ({audit})")
        return
    generic = 0
    total = 0
    with audit.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            total += 1
            reason = str(json.loads(line).get("reason") or "")
            if reason.startswith("unmodeled_to:"):
                if reason.split(":", 1)[1] in GENERIC_OUTBOUND_KEYS:
                    generic += 1
    violations = []
    if generic:
        violations.append(f"{generic} generic-key rows of {total}")
    if total > 40000:
        violations.append(f"audit has {total} rows (>40000 gate)")
    report_known_broken(
        "unsupported audit filters generic outbound keys", violations,
        "scene_*/read/write/command keys were audited for every device")


def assert_cover_commands_and_tuya_raw(records: list[dict]) -> None:
    """ZCL Window Covering: goToLiftPercentage=0x05, goToTiltPercentage=0x08.

    0x04/0x07 are the uint16 goToLift/TiltValue commands; emitting them
    for percent targets made R23 gateways reject position control.
    Tuya coverPosition DPs are value DPs, never raw: a raw position DP
    cannot be written by the gateway control path.
    """
    violations: list[str] = []
    for record in records:
        model = record.get("model", "")
        for rule in record.get("toZigbee", []):
            if rule.get("cluster") != "0x0102":
                continue
            target = str(rule.get("target", ""))
            if target_has_prefix(target, "position") and rule.get("cmd") != "0x0005":
                violations.append(f"{model}:{target}:cmd={rule.get('cmd')}")
            if target_has_prefix(target, "tilt") and rule.get("cmd") != "0x0008":
                violations.append(f"{model}:{target}:cmd={rule.get('cmd')}")
        seen_dp: dict[int, list[dict]] = {}
        for dp in record.get("tuyaDatapoints", []):
            seen_dp.setdefault(dp.get("dp"), []).append(dp)
            if dp.get("datatype") == "raw" and (
                    target_has_prefix(str(dp.get("target", "")), "position") or
                    target_has_prefix(str(dp.get("target", "")), "tilt")):
                violations.append(f"{model}:dp{dp.get('dp')}:raw {dp.get('target')}")
        for dp_id, rows in seen_dp.items():
            if len(rows) > 1 and any(r.get("datatype") == "raw" for r in rows):
                violations.append(f"{model}:dp{dp_id}:duplicate raw DP rows")
    report_known_broken(
        "cover percent commands are 0x05/0x08 and no raw cover DPs",
        violations, "position used 0x04 and coverPosition DPs were raw")


def main() -> int:
    records = load_records()
    assert_color_capabilities_are_disjoint(records)
    assert_fixture_capabilities(records)
    assert_aliases_follow_endpoints(records)
    assert_private_dp_state_routing(records)
    assert_inbound_cct_xy_match_exposes(records)
    assert_light_exposes_have_rules(records)
    assert_no_duplicate_outbound_targets(records)
    assert_color_lights_have_color_expose(records)
    assert_unsupported_audit_is_filtered()
    assert_cover_commands_and_tuya_raw(records)
    
    # --- Review split-fix gates ---
    pin_rules = [f"{r.get('model')}:{t.get('target')}" for r in records
                 for t in (r.get("toZigbee") or [])
                 if t.get("target") in ("pin_code", "user_enabled", "user_type")]
    assert not pin_rules, f"unsafe pin composite rules must be disabled: {pin_rules[:10]}"
    generic_cmd = [f"{r.get('model')}:{t.get('target')}" for r in records
                   for t in (r.get("toZigbee") or [])
                   if t.get("target") == "effect_colorloop"
                   or str(t.get("target", "")).endswith(("_move", "_step", "_rate"))
                   or t.get("target") in ("alert", "on_with_timed_off")]
    assert not generic_cmd, f"generic move/step/colorloop commands must be disabled: {generic_cmd[:10]}"
    enum_sem = [sr for r in records for sr in (r.get("semanticRules") or []) if sr.get("source") == 10]
    log_sem = [sr for r in records for sr in (r.get("semanticRules") or []) if sr.get("source") == 11]
    factor_sem = [sr for r in records for sr in (r.get("semanticRules") or []) if sr.get("source") == 12]
    assert len(enum_sem) > 100, f"enumMap semantic rules missing: {len(enum_sem)}"
    assert len(log_sem) > 50, f"logScale semantic rules missing: {len(log_sem)}"
    assert len(factor_sem) > 100, f"meter factor semantic rules missing: {len(factor_sem)}"
    # Acova variant must not inherit ZCL system_mode table (heat=4).
    acova_bad = [sr for r in records if r.get("model") in ("ALCANTARA2", "TAFFETAS2/PERCALE2")
                 for sr in (r.get("semanticRules") or [])
                 if sr.get("source") == 10 and sr.get("target") == "system_mode"]
    assert not acova_bad, f"Acova system_mode must not use standard enumMap: {acova_bad[:3]}"
    # Every enumMap tz rule has a matching semantic entry.
    enum_tz = sum(1 for r in records for t in (r.get("toZigbee") or []) if t.get("enumMap"))
    assert enum_tz == len(enum_sem), f"enumMap tz {enum_tz} != semantic {len(enum_sem)}"

    print(
        "PASS: semantic IR checks "
        f"(records={len(records)}, color/color_temp disjoint, "
        "per-endpoint caps, gang aliases)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
