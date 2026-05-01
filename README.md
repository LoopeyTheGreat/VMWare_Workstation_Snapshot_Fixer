# VMware Snapshot Fixer

A recovery environment and automated tool for diagnosing and repairing **VMware Workstation VMs rendered unbootable by CID/parentCID mismatches** in their VMDK snapshot chain.

```
The parent virtual disk has been modified since the child was created.
Module 'Disk' power on failed.
```

This error has reproduced across VMware Workstation 16, 17, and 25.x. This project provides a self-contained workspace that can be reopened every time the issue recurs, with a scripted tool that identifies and repairs the chain automatically.

---

## The Problem

VMware links snapshot delta disks together via Content ID fields (`CID` / `parentCID`) embedded in small `.vmdk` descriptor files. When these values fall out of sync — due to interrupted snapshots, antivirus interference, disk resizes, or partial writes — VMware refuses to power on the VM.

See [Issue_Description.md](Issue_Description.md) for a full technical breakdown.

---

## Quick Start

Requirements: **Python 3** · **WSL** (on Windows) or any Linux/macOS shell

```bash
# Analyze a VM (read-only, completely safe)
python3 tools/vmdk_repair.py "/mnt/c/Virual Machines/Dev_Drone_Node_1"

# Analyze with full per-file CID details
python3 tools/vmdk_repair.py "/mnt/c/Virual Machines/Dev_Drone_Node_1" --verbose

# Apply all auto-fixable repairs (timestamped backup created first)
python3 tools/vmdk_repair.py "/mnt/c/Virual Machines/Dev_Drone_Node_1" --fix

# Scan every VM under a folder
python3 tools/vmdk_repair.py "/mnt/c/Virual Machines" --scan-all

# Scan all and fix all
python3 tools/vmdk_repair.py "/mnt/c/Virual Machines" --scan-all --fix
```

No dependencies beyond the Python standard library.

---

## What the Tool Does

1. Reads the `.vmx` to find the active (leaf) disk for each virtual disk node.
2. Parses every `.vmdk` descriptor file and walks the full `parentFileNameHint` chain back to the base disk.
3. Reads `vmware.log` and surfaces the exact error lines.
4. Prints the snapshot tree from `.vmsd` with the current snapshot marked.
5. Detects all of:
   - `parentCID` mismatch (most common)
   - Sentinel `fffffffe` written in place of a real CID
   - Self-referential descriptors (`CID == parentCID`)
   - Missing parent files
   - Corrupt root-disk `parentCID`
6. For auto-fixable issues: proposes the exact change, creates a timestamped backup, and writes the fix.

### Example output

```
================================================================
  VM: /mnt/c/Virual Machines/Dev_Drone_Node_1
================================================================
  Active disks (from Dev_Drone_Node_1.vmx):
    scsi0:0 = Dev_Drone_Node_1-000007.vmdk

  Chain verification:
    [scsi0:0] Leaf disk: Dev_Drone_Node_1-000007.vmdk
    └─ 000007.vmdk  CID=3dbe4ce3  parentCID=3dbe4ce3
      └─ 000002.vmdk  CID=3dbe4ce3  parentCID=fcf71b9a
        ...
          └─ 000004.vmdk  CID=81c5c050  parentCID=fffffffe
            └─ base.vmdk  CID=c0203de4  parentCID=ffffffff

  2 issue(s) found (2 auto-fixable):
    [SELF_REF]  000007.vmdk: CID == parentCID == 3dbe4ce3
                FIX: assign new CID e0f167d3 + update children
    [MISMATCH]  000004.vmdk: parentCID=fffffffe but parent has CID=c0203de4
                FIX: set parentCID fffffffe → c0203de4
```

---

## Safety

- **No writes without a backup.** Every `--fix` run creates `_cid_repair_backup_YYYYMMDD_HHMMSS/` inside the VM folder before touching any file.
- **Never modifies binary extent files** (`-s001.vmdk`, `-s002.vmdk`, etc.) — only small text descriptor files.
- **Never deletes files.**
- Analysis runs (`--verbose`, `--scan-all` without `--fix`) are entirely read-only.

---

## AI-Assisted Recovery

This workspace includes a `.github/copilot-instructions.md` file that guides GitHub Copilot (or any compatible AI assistant) through the full repair workflow when you open the workspace in VS Code. Open the workspace, describe which VM is broken, and the assistant will run the tool, interpret the output, and walk you through any edge cases that require manual review.

---

## Repository Structure

```
Snapshot_Fixer/
├── README.md
├── LICENSE
├── Issue_Description.md          # Full technical background
├── .github/
│   └── copilot-instructions.md   # AI assistant repair guide
├── tools/
│   └── vmdk_repair.py            # Automated chain analyzer & repair tool
└── _AI_Notes_/
    └── Perplexity_Results.md     # Background research notes
```

---

## Common Causes

| Cause | Details |
|---|---|
| Interrupted snapshot operation | Power loss or force-quit during create/delete/commit |
| Antivirus on-access scanning | AV locks or modifies VM files mid-operation |
| Disk resize with snapshots present | Rewrite of base descriptor does not propagate to children |
| Moving VM folder manually | Bypasses VMware's migration path |
| Cross-version snapshot commits | Major Workstation version upgrades with pending snapshots |

**Prevention:** exclude VM directories from AV scanning, never force-terminate Workstation during snapshot operations, avoid resizing disks while snapshots exist.

---

## License

MIT — see [LICENSE](LICENSE).
