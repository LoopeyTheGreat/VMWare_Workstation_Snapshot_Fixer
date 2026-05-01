#!/usr/bin/env python3
"""
VMware Workstation VMDK Chain Analyzer and Repair Tool
=======================================================
Diagnoses and repairs CID/parentCID mismatches that produce:

  "The parent virtual disk has been modified since the child was created.
   Module 'Disk' power on failed."

Usage
-----
  Analyze only (safe, no writes):
    python vmdk_repair.py "/mnt/c/Virual Machines/Dev_Drone_Node_1"
    python vmdk_repair.py "/mnt/c/Virual Machines/Dev_Drone_Node_1" --verbose

  Apply fixes (auto-backup created before any write):
    python vmdk_repair.py "/mnt/c/Virual Machines/Dev_Drone_Node_1" --fix

  Scan all VMs in a folder (read-only):
    python vmdk_repair.py "/mnt/c/Virual Machines" --scan-all
    python vmdk_repair.py "/mnt/c/Virual Machines" --scan-all --fix
"""

import os
import re
import sys
import shutil
import argparse
import datetime
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Sentinel values
# ---------------------------------------------------------------------------
CID_NO_PARENT = "ffffffff"      # valid only on the root (base) disk
CID_CORRUPT   = "fffffffe"      # written when VMware cannot determine the CID


def _generate_unique_cid(existing_cids: set) -> str:
    """Return a random 8-hex-digit CID that does not collide with any existing value."""
    import random
    for _ in range(1000):
        candidate = format(random.randint(1, 0xFFFFFFFD), "08x")
        if candidate not in existing_cids and candidate not in (CID_NO_PARENT, CID_CORRUPT):
            return candidate
    raise RuntimeError("Could not generate a unique CID after 1000 attempts")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_vmdk_descriptor(path: Path) -> Optional[dict]:
    """
    Parse a VMDK descriptor (small text) file.
    Returns None if the file is a binary extent (e.g. -s001.vmdk).
    """
    try:
        with open(path, "r", encoding="windows-1252", errors="replace") as fh:
            # Descriptors are always in the first few KB; binary extents are not text.
            content = fh.read(8192)

        if "# Disk DescriptorFile" not in content:
            return None  # binary extent — skip

        result: dict = {"path": str(path), "name": path.name, "raw": content}

        for field, pattern in [
            ("CID",                r"^CID=([0-9a-fA-F]+)"),
            ("parentCID",          r"^parentCID=([0-9a-fA-F]+)"),
            ("parentFileNameHint", r'^parentFileNameHint="([^"]*)"'),
            ("createType",         r'^createType="([^"]*)"'),
            ("longContentID",      r'ddb\.longContentID\s*=\s*"([^"]*)"'),
        ]:
            m = re.search(pattern, content, re.MULTILINE)
            if m:
                result[field] = m.group(1)

        # Normalize hex fields to lower-case
        for field in ("CID", "parentCID"):
            if field in result:
                result[field] = result[field].lower()

        return result

    except Exception as exc:
        print(f"  [WARN] Could not parse {path.name}: {exc}")
        return None


def parse_vmsd(path: Path) -> dict:
    """
    Parse a .vmsd snapshot database into a dict keyed by snapshot UID.
    Also exposes _current, _numSnapshots, _lastUID as metadata keys.
    """
    raw: dict = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    key, _, val = line.partition("=")
                    raw[key.strip()] = val.strip().strip('"')
    except Exception as exc:
        print(f"  [WARN] Could not parse {path.name}: {exc}")
        return {}

    snapshots: dict = {
        "_current":       raw.get("snapshot.current"),
        "_lastUID":       raw.get("snapshot.lastUID"),
        "_numSnapshots":  raw.get("snapshot.numSnapshots", "0"),
    }

    num = int(raw.get("snapshot.numSnapshots", "0"))
    for i in range(num):
        prefix = f"snapshot{i}"
        uid = raw.get(f"{prefix}.uid")
        if uid is None:
            continue
        snap: dict = {
            "uid":         uid,
            "filename":    raw.get(f"{prefix}.filename", ""),
            "displayName": raw.get(f"{prefix}.displayName", f"snapshot{i}"),
            "parent":      raw.get(f"{prefix}.parent"),
            "disks":       {},
        }
        j = 0
        while True:
            fname = raw.get(f"{prefix}.disk{j}.fileName")
            if fname is None:
                break
            node = raw.get(f"{prefix}.disk{j}.node", f"disk{j}")
            snap["disks"][node] = fname
            j += 1
        snapshots[uid] = snap

    return snapshots


def parse_vmx_disks(path: Path) -> dict:
    """
    Extract active disk fileName for every disk node (scsi/ide/sata/nvme) in the VMX.
    Returns {node_string: filename, ...}
    """
    disks: dict = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(
                    r"^((?:scsi|ide|sata|nvme)\d+:\d+)\.fileName\s*=\s*\"([^\"]*)\"\s*$",
                    line.strip(), re.IGNORECASE,
                )
                if m:
                    disks[m.group(1).lower()] = m.group(2)
    except Exception as exc:
        print(f"  [WARN] Could not parse {path.name}: {exc}")
    return disks


def read_vmware_log_errors(vm_dir: Path, max_lines: int = 60) -> list:
    """Return the last N relevant lines from vmware.log."""
    keywords = [
        "cid", "parentcid", "mismatch", "content id",
        "parent virtual disk", "module", "disk", "power on failed",
        "cannot open",
    ]
    hits = []
    log_path = vm_dir / "vmware.log"
    if not log_path.exists():
        return hits
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if any(kw in line.lower() for kw in keywords):
                    hits.append(line.rstrip())
    except Exception:
        pass
    return hits[-max_lines:]


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def collect_descriptors(vm_dir: Path, verbose: bool) -> dict:
    """
    Parse every VMDK descriptor file in vm_dir.
    Skips binary extent files (-sNNN.vmdk pattern).
    Returns {filename: descriptor_dict}
    """
    descriptors: dict = {}
    for vmdk in sorted(vm_dir.glob("*.vmdk")):
        if re.search(r"-s\d+\.vmdk$", vmdk.name, re.IGNORECASE):
            continue  # binary extent
        desc = parse_vmdk_descriptor(vmdk)
        if desc:
            descriptors[vmdk.name] = desc
            if verbose:
                hint = desc.get("parentFileNameHint", "(none)")
                print(
                    f"    {vmdk.name:45s}  "
                    f"CID={desc.get('CID','?'):8s}  "
                    f"parentCID={desc.get('parentCID','?'):8s}  "
                    f"parent={hint}"
                )
    return descriptors


def walk_chain(start_name: str, descriptors: dict) -> list:
    """
    Walk parentFileNameHint links from start_name to the base disk.
    Returns list of descriptor dicts ordered leaf → base.
    Stops if a loop is detected or a descriptor is missing.
    """
    chain = []
    current = start_name
    visited: set = set()
    while current and current not in visited:
        visited.add(current)
        desc = descriptors.get(current)
        if not desc:
            chain.append({"name": current, "_missing": True})
            break
        chain.append(desc)
        current = desc.get("parentFileNameHint")
    return chain


def check_chain(chain: list) -> list:
    """
    Inspect a chain (leaf → base) and return a list of issue dicts.
    Each issue has: file, kind, detail, fix_field, fix_old, fix_new.
    """
    issues = []
    for i, desc in enumerate(chain):
        name  = desc.get("name", "?")
        cid   = desc.get("CID",       "")
        pcid  = desc.get("parentCID", "")
        hint  = desc.get("parentFileNameHint")

        if desc.get("_missing"):
            issues.append({
                "file":   name,
                "kind":   "MISSING",
                "detail": f"Descriptor file '{name}' not found in VM directory",
            })
            continue

        # Self-referential: CID == parentCID
        if cid and cid == pcid and cid not in (CID_NO_PARENT, CID_CORRUPT):
            new_cid = _generate_unique_cid({d.get("CID", "") for d in chain})
            issues.append({
                "file":      name,
                "kind":      "SELF_REF",
                "detail":    f"CID == parentCID == {cid}  (self-referential — corrupt)",
                "fix_field": "CID",
                "fix_old":   cid,
                "fix_new":   new_cid,
                "_chain":    chain,  # needed to update children
            })

        # Corrupt CID sentinel on a non-root disk
        if cid == CID_CORRUPT:
            issues.append({
                "file":   name,
                "kind":   "CORRUPT_CID",
                "detail": f"CID={CID_CORRUPT} (sentinel — descriptor is damaged)",
            })

        if not hint:
            # Base disk — parentCID must be ffffffff
            if pcid != CID_NO_PARENT:
                issues.append({
                    "file":   name,
                    "kind":   "BAD_BASE_PCID",
                    "detail": f"No parentFileNameHint but parentCID={pcid} (expected {CID_NO_PARENT})",
                })
            continue  # no parent to cross-check

        # Look at the parent descriptor (next item in chain, or the dict directly)
        parent_desc = chain[i + 1] if i + 1 < len(chain) else None
        if parent_desc is None or parent_desc.get("_missing"):
            issues.append({
                "file":   name,
                "kind":   "MISSING_PARENT",
                "detail": f"parentFileNameHint={hint!r} but parent descriptor not found",
            })
            continue

        expected_pcid = parent_desc.get("CID", "")

        if expected_pcid in ("", CID_CORRUPT, CID_NO_PARENT):
            issues.append({
                "file":   name,
                "kind":   "PARENT_CORRUPT_CID",
                "detail": (
                    f"Parent '{hint}' has CID={expected_pcid!r} which is a sentinel value — "
                    "cannot automatically repair"
                ),
            })
            continue

        if pcid != expected_pcid:
            issues.append({
                "file":      name,
                "kind":      "MISMATCH",
                "detail":    f"parentCID={pcid} but parent '{hint}' has CID={expected_pcid}",
                "fix_field": "parentCID",
                "fix_old":   pcid,
                "fix_new":   expected_pcid,
            })

    return issues


# ---------------------------------------------------------------------------
# Repair
# ---------------------------------------------------------------------------

def backup_file(vmdk_path: Path, backup_dir: Path) -> bool:
    """Copy vmdk_path into backup_dir, preserving metadata."""
    try:
        shutil.copy2(vmdk_path, backup_dir / vmdk_path.name)
        return True
    except Exception as exc:
        print(f"  [ERROR] Backup failed for {vmdk_path.name}: {exc}")
        return False


def apply_cid_fix(vmdk_path: Path, old_cid: str, new_cid: str) -> bool:
    """
    Replace exactly one occurrence of `CID=<old_cid>` (the disk's own CID, not parentCID)
    with `CID=<new_cid>`. Matches only the bare `CID=` line, not `parentCID=`.
    """
    try:
        with open(vmdk_path, "r", encoding="windows-1252", errors="replace") as fh:
            content = fh.read()

        # Use word-boundary-style match: CID= not preceded by 'parent'
        old_token = f"\nCID={old_cid}"
        new_token = f"\nCID={new_cid}"

        if content.count(old_token) != 1:
            print(
                f"  [ERROR] Expected exactly 1 occurrence of 'CID={old_cid}' in {vmdk_path.name}, "
                f"found {content.count(old_token)} — skipping."
            )
            return False

        new_content = content.replace(old_token, new_token, 1)

        with open(vmdk_path, "w", encoding="windows-1252") as fh:
            fh.write(new_content)

        return True
    except Exception as exc:
        print(f"  [ERROR] Could not write {vmdk_path.name}: {exc}")
        return False


def apply_parentcid_fix(vmdk_path: Path, old_cid: str, new_cid: str) -> bool:
    """
    Replace exactly one occurrence of `parentCID=<old_cid>` with `parentCID=<new_cid>`.
    Returns True on success.
    """
    try:
        with open(vmdk_path, "r", encoding="windows-1252", errors="replace") as fh:
            content = fh.read()

        old_token = f"parentCID={old_cid}"
        new_token = f"parentCID={new_cid}"

        if content.count(old_token) != 1:
            print(
                f"  [ERROR] Expected exactly 1 occurrence of '{old_token}' in {vmdk_path.name}, "
                f"found {content.count(old_token)} — skipping."
            )
            return False

        new_content = content.replace(old_token, new_token, 1)

        with open(vmdk_path, "w", encoding="windows-1252") as fh:
            fh.write(new_content)

        return True
    except Exception as exc:
        print(f"  [ERROR] Could not write {vmdk_path.name}: {exc}")
        return False


# ---------------------------------------------------------------------------
# Main analysis entry point
# ---------------------------------------------------------------------------

def analyze_vm(vm_dir: Path, verbose: bool = False) -> dict:
    """
    Full analysis of one VM directory.
    Returns a report dict with keys: vm_dir, issues, fixable_issues, chains.
    """
    print(f"\n{'=' * 64}")
    print(f"  VM: {vm_dir}")
    print(f"{'=' * 64}")

    report: dict = {
        "vm_dir":        str(vm_dir),
        "issues":        [],
        "fixable_issues": [],
        "chains":        {},
    }

    # --- VMX ---
    vmx_candidates = [f for f in vm_dir.glob("*.vmx") if f.suffix == ".vmx"]
    if not vmx_candidates:
        print("  [ERROR] No .vmx file found — cannot determine active disk.")
        return report
    vmx_path = vmx_candidates[0]

    vmx_disks = parse_vmx_disks(vmx_path)
    print(f"\n  Active disks (from {vmx_path.name}):")
    for node, fname in vmx_disks.items():
        print(f"    {node} = {fname}")
    if not vmx_disks:
        print("    (none found — VMX may be malformed)")

    # --- vmware.log ---
    log_errors = read_vmware_log_errors(vm_dir)
    if log_errors:
        print(f"\n  Recent error lines from vmware.log ({len(log_errors)} matches):")
        for line in log_errors[-15:]:
            print(f"    {line}")

    # --- Descriptors ---
    print(f"\n  VMDK descriptors found in {vm_dir.name}:")
    descriptors = collect_descriptors(vm_dir, verbose=verbose)
    if not verbose:
        print(f"    {len(descriptors)} descriptor file(s) parsed.")

    # --- VMSD ---
    vmsd_candidates = list(vm_dir.glob("*.vmsd"))
    if vmsd_candidates:
        snapshots = parse_vmsd(vmsd_candidates[0])
        current_uid = snapshots.get("_current")
        print(f"\n  Snapshot tree (from {vmsd_candidates[0].name}):")
        for uid, snap in snapshots.items():
            if uid.startswith("_"):
                continue
            marker = "  ← CURRENT" if uid == current_uid else ""
            disks_str = ", ".join(f"{n}={d}" for n, d in snap["disks"].items())
            parent_str = snap.get("parent") or "root"
            print(
                f"    uid={uid:3s}  '{snap['displayName']}'  "
                f"parent={parent_str!r}  "
                f"disks=[{disks_str}]{marker}"
            )

    # --- Walk and check each active disk chain ---
    print(f"\n  Chain verification:")
    all_issues = []

    for node, active_disk in vmx_disks.items():
        if not active_disk.lower().endswith(".vmdk"):
            continue

        print(f"\n    [{node}] Leaf disk: {active_disk}")
        chain = walk_chain(active_disk, descriptors)

        # Print chain summary
        for depth, desc in enumerate(chain):
            name  = desc.get("name", "?")
            cid   = desc.get("CID",       "?")
            pcid  = desc.get("parentCID", "?")
            hint  = desc.get("parentFileNameHint", "")
            prefix = "    " + ("  " * depth)
            if desc.get("_missing"):
                print(f"{prefix}└─ {name}  [MISSING]")
            else:
                print(f"{prefix}└─ {name}  CID={cid}  parentCID={pcid}")

        issues = check_chain(chain)
        report["chains"][node] = {"chain": chain, "issues": issues}
        all_issues.extend(issues)

    # --- Summary ---
    print(f"\n  {'─' * 60}")
    if not all_issues:
        print("  No CID chain issues detected.")
    else:
        fixable   = [i for i in all_issues if i.get("fix_new")]
        unfixable = [i for i in all_issues if not i.get("fix_new")]

        print(f"  {len(all_issues)} issue(s) found "
              f"({len(fixable)} auto-fixable, {len(unfixable)} require manual review):")

        for issue in fixable:
            action = (
                f"set parentCID {issue['fix_old']} → {issue['fix_new']}"
                if issue["fix_field"] == "parentCID"
                else f"assign new CID {issue['fix_new']} (was {issue['fix_old']}) + update children"
            )
            print(f"    [{issue['kind']}]  {issue['file']}: {issue['detail']}")
            print(f"                FIX: {action}")

        for issue in unfixable:
            print(f"    [{issue['kind']}]  {issue['file']}: {issue['detail']}")

    report["issues"]         = all_issues
    report["fixable_issues"] = [i for i in all_issues if i.get("fix_new")]
    return report


# ---------------------------------------------------------------------------
# Fix application
# ---------------------------------------------------------------------------

def apply_fixes(report: dict) -> bool:
    """
    Apply all fixable issues in report to the VMDK descriptor files.
    Creates a timestamped backup directory first.
    Returns True if all fixes succeeded.
    """
    fixes = report["fixable_issues"]
    vm_dir = Path(report["vm_dir"])

    if not fixes:
        print("\n  Nothing to fix.")
        return True

    # Create backup
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = vm_dir / f"_cid_repair_backup_{ts}"
    backup_dir.mkdir(exist_ok=True)
    print(f"\n  Backup directory: {backup_dir.name}")

    all_ok = True
    for fix in fixes:
        vmdk_path = vm_dir / fix["file"]
        if not vmdk_path.exists():
            print(f"  [ERROR] {fix['file']} not found — skipping.")
            all_ok = False
            continue

        if not backup_file(vmdk_path, backup_dir):
            all_ok = False
            continue

        if fix.get("fix_field") == "parentCID":
            ok = apply_parentcid_fix(vmdk_path, fix["fix_old"], fix["fix_new"])
            if ok:
                print(
                    f"  [FIXED] {fix['file']}: "
                    f"parentCID {fix['fix_old']} → {fix['fix_new']}"
                )
            else:
                all_ok = False

        elif fix.get("fix_field") == "CID" and fix["kind"] == "SELF_REF":
            # Replace the disk's own CID and update all immediate children
            old_cid = fix["fix_old"]
            new_cid = fix["fix_new"]
            ok = apply_cid_fix(vmdk_path, old_cid, new_cid)
            if ok:
                print(f"  [FIXED] {fix['file']}: CID {old_cid} → {new_cid}")
                # Update every descriptor in vm_dir whose parentCID points to old_cid
                # AND whose parentFileNameHint names this file
                disk_name = fix["file"]
                for child_path in sorted(vm_dir.glob("*.vmdk")):
                    if re.search(r"-s\d+\.vmdk$", child_path.name, re.IGNORECASE):
                        continue
                    child_desc = parse_vmdk_descriptor(child_path)
                    if (
                        child_desc
                        and child_desc.get("parentCID") == old_cid
                        and child_desc.get("parentFileNameHint") == disk_name
                    ):
                        backup_file(child_path, backup_dir)
                        child_ok = apply_parentcid_fix(child_path, old_cid, new_cid)
                        if child_ok:
                            print(f"  [FIXED] {child_path.name}: parentCID {old_cid} → {new_cid}  (child update)")
                        else:
                            all_ok = False
            else:
                all_ok = False

    return all_ok


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def find_vm_dirs(root: Path) -> list:
    """Return all immediate subdirectories of root that contain a .vmx file."""
    return sorted(
        d for d in root.iterdir()
        if d.is_dir() and not d.name.startswith("_") and list(d.glob("*.vmx"))
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "vm_path",
        help="Path to a VM directory, or parent folder when using --scan-all",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Apply fixes (automatic backup created before any write)",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Print CID info for every descriptor file found",
    )
    parser.add_argument(
        "--scan-all",
        action="store_true",
        help="Scan every VM subdirectory under vm_path",
    )
    args = parser.parse_args()

    vm_path = Path(args.vm_path)
    if not vm_path.exists():
        print(f"Error: Path not found: {vm_path}")
        sys.exit(1)

    if args.scan_all:
        vm_dirs = find_vm_dirs(vm_path)
        if not vm_dirs:
            print(f"No VM subdirectories (containing a .vmx) found under {vm_path}")
            sys.exit(1)
        print(f"Found {len(vm_dirs)} VM(s) under {vm_path}")

        all_reports = [analyze_vm(d, verbose=args.verbose) for d in vm_dirs]

        # Scan summary
        print(f"\n{'=' * 64}")
        print(f"SCAN SUMMARY — {len(vm_dirs)} VM(s)")
        print(f"{'=' * 64}")
        needs_repair = [r for r in all_reports if r["issues"]]
        if not needs_repair:
            print("All VMs: No CID chain issues detected.")
        else:
            print(f"{len(needs_repair)} VM(s) with issues:")
            for r in needs_repair:
                vm_name = Path(r["vm_dir"]).name
                total   = len(r["issues"])
                fixable = len(r["fixable_issues"])
                print(f"  {vm_name}: {total} issue(s), {fixable} auto-fixable")

        if args.fix:
            for r in needs_repair:
                if r["fixable_issues"]:
                    print(f"\nApplying fixes to {Path(r['vm_dir']).name}...")
                    apply_fixes(r)
        elif needs_repair:
            print("\nRun with --fix to apply auto-fixable repairs.")

    else:
        # Single VM
        # If the user accidentally passed a parent folder, be helpful.
        if not list(vm_path.glob("*.vmx")) and vm_path.is_dir():
            sub = find_vm_dirs(vm_path)
            if sub:
                print(f"No .vmx found directly in '{vm_path}'.")
                print(f"Did you mean one of: {[d.name for d in sub]}?")
                print("Use --scan-all to analyze all subdirectories.")
            else:
                print(f"No .vmx found in '{vm_path}'.")
            sys.exit(1)

        report = analyze_vm(vm_path, verbose=args.verbose)

        if report["fixable_issues"]:
            if args.fix:
                print(f"\nApplying {len(report['fixable_issues'])} fix(es)...")
                ok = apply_fixes(report)
                if ok:
                    print("\nRe-running analysis to verify...")
                    verify = analyze_vm(vm_path)
                    if not verify["issues"]:
                        print("\nAll issues resolved. The VM should now boot.")
                    else:
                        print(
                            f"\n{len(verify['issues'])} issue(s) remain after repair. "
                            "Manual inspection required."
                        )
            else:
                print(
                    f"\n{len(report['fixable_issues'])} fix(es) available. "
                    "Run with --fix to apply (backups are created automatically)."
                )
        elif report["issues"]:
            print(
                "\nIssues found but none can be repaired automatically. "
                "See above for details — manual intervention required."
            )


if __name__ == "__main__":
    main()
