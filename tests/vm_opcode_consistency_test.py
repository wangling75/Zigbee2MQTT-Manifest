#!/usr/bin/env python3
"""VM_OP in the generator must match VmOpcode in the firmware header.

Upstream/firmware opcode changes then fail the build loudly with the
exact instruction name, instead of silently writing a bad bundle.
"""
import re, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
gen = (ROOT / "tools/z2m_bundle_generator.mjs").read_text()
hdr = (ROOT / "tests/runtime/include/converter_types.h").read_text()

m = re.search(r"const VM_OP = \{([^}]+)\}", gen)
assert m, "VM_OP table not found in generator"
vm_op = {k: int(v, 16) for k, v in re.findall(r"(\w+):\s*(0x[0-9A-Fa-f]+)", m.group(1))}

m = re.search(r"enum class VmOpcode[^{]*\{([^}]+)\}", hdr)
assert m, "VmOpcode enum not found in header"
fw = {k: int(v, 16) for k, v in re.findall(r"(\w+)\s*=\s*(0x[0-9A-Fa-f]+)", m.group(1))}

errors = []
for name, val in vm_op.items():
    if name not in fw:
        errors.append(f"{name}: in generator VM_OP but not in firmware header")
    elif fw[name] != val:
        errors.append(f"{name}: generator 0x{val:04X} != firmware 0x{fw[name]:04X}")

# every VM_OP.X used in generator must be defined in the table
for name in sorted(set(re.findall(r"VM_OP\.(\w+)", gen))):
    if name not in vm_op:
        errors.append(f"{name}: used in generator but missing from VM_OP table")

if errors:
    print("FAIL vm opcode consistency:")
    [print(" -", e) for e in errors]
    sys.exit(1)
print(f"PASS: vm opcode consistency ({len(vm_op)} opcodes match firmware header)")
