# VMware Workstation — Snapshot CID/parentCID Mismatch

## The Error

```
The parent virtual disk has been modified since the child was created.
The content ID of the parent virtual disk does not match
the corresponding parent content ID in the child.

Cannot open the disk '<path>\<VM>-000007.vmdk' or one
of the snapshot disks it depends on.

Module 'Disk' power on failed.
Failed to start the virtual machine.
```

This error has reproduced across VMware Workstation versions 16, 17, and 25.x. It blocks VM
power-on with no data loss — the disk chain is intact but VMware refuses to mount it.

---

## Root Cause — How VMDK Snapshot Chains Work

Every `.vmdk` descriptor file carries two key fields:

| Field | Meaning |
|---|---|
| `CID` | Content ID — a 32-bit hex value uniquely identifying this disk state |
| `parentCID` | The `CID` value the author recorded for the parent disk at creation time |
| `parentFileNameHint` | Filename of the parent descriptor |

When VMware powers on a VM it walks the chain from the active delta disk
back to the base disk, verifying at every step that `child.parentCID == parent.CID`.
If any link fails this check, it refuses to start.

### Healthy chain example

```
base.vmdk          CID=c0203de4  parentCID=ffffffff   (ffffffff = no parent / root)
  └─ 000004.vmdk   CID=81c5c050  parentCID=c0203de4   ✓ matches base CID
       └─ 000001.vmdk  CID=e788b884  parentCID=81c5c050  ✓
            └─ 000003.vmdk  CID=fcf71b9a  parentCID=e788b884  ✓
                 └─ 000002.vmdk  CID=3dbe4ce3  parentCID=fcf71b9a  ✓
                      └─ 000007.vmdk  CID=<new>  parentCID=3dbe4ce3  ✓  ← VMX boots here
```

### Broken chain example (Dev_Drone_Node_1 as observed)

```
base.vmdk          CID=c0203de4  parentCID=ffffffff
  └─ 000004.vmdk   CID=81c5c050  parentCID=fffffffe   ✗ MISMATCH — should be c0203de4
       └─ 000001.vmdk  ...
```

VMware sees `fffffffe` in 000004's `parentCID` field, compares it to base's `CID=c0203de4`,
and refuses to continue. The `fffffffe` sentinel means "no valid CID was recorded",
a sign the descriptor was corrupted or written by a failed snapshot operation.

---

## Known Causes

1. **Interrupted snapshot create/delete/commit** — power loss or force-quit during the operation
   leaves descriptor files partially written.
2. **Antivirus or backup agents** scanning VM files while the VM is running or mid-snapshot.
3. **Disk resize with snapshots present** — VMware (and third-party tools) sometimes rewrite
   the base disk descriptor with a new CID without updating children's `parentCID`.
4. **Moving or copying VM folders** without using VMware's own migration path.
5. **Manual edits** to descriptor files that reset CID to a default or sentinel value.
6. **Cross-version snapshot commits** — committing snapshots across major Workstation version
   upgrades occasionally produces malformed descriptors.

---

## Sentinel Values

| Value | Meaning |
|---|---|
| `ffffffff` | No parent — valid only on the base (root) disk |
| `fffffffe` | Corrupt / unknown — should never appear in a healthy chain |
| `CID == parentCID` | Self-referential — sign of corruption; a disk should never be its own parent |

---

## Recovery Strategy

### Safe automated fix (most common case)

The `parentCID` field in the broken child descriptor is wrong; the actual parent
file is present and healthy. Fix: overwrite `parentCID` with the parent file's actual `CID`.

**This is reversible** — a timestamped backup of the original descriptor is created before
any write is made.

### Manual fix required when

- The parent `.vmdk` file itself is missing or its own `CID` is a sentinel value.
- Multiple layers of the chain are broken.
- The `.vmsd` snapshot database is inconsistent with the files on disk.
- `fffffffe` or `ffffffff` appears as a non-root disk's `CID` (not just `parentCID`).

---

## Files Involved in a Repair

| File | Role |
|---|---|
| `<VM>.vmx` | Active disk configuration — `scsi0:0.fileName` shows the leaf (newest) disk |
| `<VM>.vmsd` | Snapshot tree database — maps UIDs to display names and disk files |
| `<VM>-NNNNNN.vmdk` | Delta descriptor for snapshot N — contains CID/parentCID |
| `<VM>.vmdk` | Base disk descriptor — root of the chain (`parentCID=ffffffff`) |
| `vmware.log` | Runtime log — contains the exact disk name that caused the mismatch |

---

## This Project

This workspace is a **reusable recovery environment** for diagnosing and repairing
VMware Workstation VMs affected by this issue. It is intended to be reopened whenever
the problem recurs.

### Structure

```
Snapshot_Fixer/
  Issue_Description.md          ← this file
  .github/
    copilot-instructions.md     ← AI assistant repair guide
  tools/
    vmdk_repair.py              ← automated chain analyzer and repair tool
  _AI_Notes_/
    Perplexity_Results.md       ← background research
```

### Quick Start

```bash
# Analyze a VM (read-only, safe)
python tools/vmdk_repair.py "C:/Virual Machines/Dev_Drone_Node_1"

# Analyze all VMs in a folder
python tools/vmdk_repair.py "C:/Virual Machines" --scan-all

# Apply fixes (auto-backups before any write)
python tools/vmdk_repair.py "C:/Virual Machines/Dev_Drone_Node_1" --fix
```

---

## Prevention

- Exclude VM directories from antivirus on-access scanning.
- Never force-terminate VMware Workstation during snapshot operations.
- Avoid resizing disks while snapshots exist.
- Avoid nesting more than 3–4 snapshot levels; commit old snapshots regularly.
- Do not use snapshots as a backup strategy — use a dedicated backup solution.
