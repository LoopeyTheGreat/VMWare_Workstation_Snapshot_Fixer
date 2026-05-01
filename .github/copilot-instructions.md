# Snapshot Fixer — AI Assistant Instructions

## Purpose of This Workspace

You are operating inside a **VMware Workstation VM recovery environment**.
Virtual machines in this workspace have been rendered unbootable by a CID/parentCID mismatch
in their VMDK snapshot chain. Your job is to diagnose the exact break in the chain and repair it.

Read `Issue_Description.md` for full background before proceeding.

---

## Workspace Layout

```
c:\Virual Machines\          ← primary VM storage (Windows host path)
  <VM_Name>/                 ← one folder per VM
    <VM>.vmx                 ← VM config; scsi0:0.fileName = active (leaf) disk
    <VM>.vmsd                ← snapshot tree database
    <VM>.vmdk                ← base disk descriptor (parentCID=ffffffff)
    <VM>-000001.vmdk         ← snapshot delta descriptors
    <VM>-000002.vmdk
    ...
    vmware.log               ← most recent run log; contains exact failure disk name
    vmware-0.log             ← older logs

d:\Virtual Machines\         ← secondary VM storage (may also contain affected VMs)

Snapshot_Fixer\
  tools\
    vmdk_repair.py           ← primary diagnostic and repair tool
```

WSL is available. Use Linux paths (`/mnt/c/Virual Machines/...`) when running shell commands.

---

## Repair Workflow

Follow this sequence every time. Do not skip steps.

### Step 1 — Identify the failing VM

If the user has not specified which VM, ask. If vmware.log is readable, find the disk name:

```bash
grep -i "CID\|parentCID\|mismatch\|content ID\|Disk.*power" \
  "/mnt/c/Virual Machines/<VM_Name>/vmware.log" | tail -30
```

The log will name the specific `-NNNNNN.vmdk` file that failed the check.

### Step 2 — Run the analysis tool (read-only, always safe)

```bash
python3 "/mnt/c/Virual Machines/Snapshot_Fixer/tools/vmdk_repair.py" \
  "/mnt/c/Virual Machines/<VM_Name>" --verbose
```

Read the full output. The tool will:
- Print each descriptor's CID and parentCID
- Walk the chain the VMX actually boots from
- Flag every mismatch with `[MISMATCH]`
- Propose exact parentCID corrections

### Step 3 — Validate the proposed fixes manually

Before applying, confirm:

1. The **parent file named in `parentFileNameHint`** physically exists in the folder.
2. The parent file's `CID` is a real 8-hex-digit value (not `ffffffff` or `fffffffe`).
3. The proposed new `parentCID` is exactly that value.
4. No disk in the chain has `CID == parentCID` (self-referential — different problem, see below).

If all checks pass, proceed to Step 4. Otherwise see **Edge Cases** below.

### Step 4 — Apply fixes

```bash
python3 "/mnt/c/Virual Machines/Snapshot_Fixer/tools/vmdk_repair.py" \
  "/mnt/c/Virual Machines/<VM_Name>" --fix
```

The tool creates a timestamped backup directory (`_cid_repair_backup_YYYYMMDD_HHMMSS/`)
inside the VM folder before writing any file. **Never skip the backup.**

### Step 5 — Verify

Re-run the analysis tool to confirm zero issues remain:

```bash
python3 "/mnt/c/Virual Machines/Snapshot_Fixer/tools/vmdk_repair.py" \
  "/mnt/c/Virual Machines/<VM_Name>"
```

Expected final output: `No CID chain issues detected.`

### Step 6 — Test boot

Instruct the user to open the VM in VMware Workstation and attempt power-on.
If it fails again, collect the new `vmware.log` and repeat from Step 1.

---

## Reading VMDK Descriptors Manually

If you need to inspect a descriptor directly:

```bash
head -30 "/mnt/c/Virual Machines/<VM_Name>/<VM>-000004.vmdk"
```

The relevant fields are in the first ~10 lines:
```
CID=81c5c050
parentCID=fffffffe          ← WRONG if parent exists; should match parent's CID
parentFileNameHint="Dev_Drone_Node_1.vmdk"
```

To fix manually (only if the tool cannot):
```bash
sed -i 's/^parentCID=fffffffe$/parentCID=c0203de4/' \
  "/mnt/c/Virual Machines/<VM_Name>/<VM>-000004.vmdk"
```
Always back up the file first with `cp` before using `sed -i`.

---

## Reading the Snapshot Tree

```bash
cat "/mnt/c/Virual Machines/<VM_Name>/<VM>.vmsd"
```

Key fields:
- `snapshot.current` — UID of the snapshot the VM is currently at
- `snapshotN.disk0.fileName` — the delta `.vmdk` for that snapshot
- `snapshotN.parent` — UID of the parent snapshot

The chain you must repair is: **VMX active disk → snapshot chain → base disk**.
Cross-reference the `.vmsd` tree with the `parentFileNameHint` values to confirm
which deltas are in the active chain vs. orphaned.

---

## Edge Cases

### `parentCID=fffffffe` (sentinel — most common)
The parent file exists but the descriptor was corrupted. Fix: set `parentCID` to the
actual parent file's `CID`. The repair tool handles this automatically.

### `CID=fffffffe` (the disk itself has a corrupt CID)
The descriptor file itself is damaged. Do **not** attempt to invent a CID.
Check whether the `.vmsd` has a safe earlier snapshot to boot from instead.

### `CID == parentCID` (self-referential)
The disk was written with the same value for both fields. The disk's `CID` needs
a new unique value. Generate one: `python3 -c "import random; print(hex(random.randint(1,0xFFFFFFFE))[2:].zfill(8))"`.
Update the disk's `CID` and then update all children of that disk to use the new value
as their `parentCID`.

### Missing parent file
If `parentFileNameHint` points to a file that does not exist on disk, you cannot repair
this link automatically. Options:
1. If the `.vmsd` shows a healthy earlier snapshot that avoids this disk, use that instead
   by updating `scsi0:0.fileName` in the `.vmx` to point to that earlier delta.
2. If the base `.vmdk` is missing, data recovery tools are required — outside scope here.

### Multiple deltas with same broken `parentCID`
Apply all fixes in the same pass. The tool reports them all; `--fix` applies them all.

### VM has multiple virtual disks
Each disk node (`scsi0:0`, `scsi0:1`, etc.) has its own independent chain.
The `.vmsd` stores separate `disk0`, `disk1` entries per snapshot.
Run analysis and fix for each node independently.

---

## Safety Rules

- **Never edit binary extent files** (`-s001.vmdk`, `-s002.vmdk`, etc.). Only edit the
  small text descriptor files (no `-sNNN` suffix).
- **Always confirm a backup exists** before writing any file.
- **Never delete files** from the VM folder, even orphaned deltas.
- **Never change a disk's `CID`** unless the edge case above explicitly requires it.
  Changing a `CID` requires updating all children — the tool does not do this automatically.
- **Do not modify `.vmsd`** unless you are redirecting the VM to a different snapshot.
  Incorrect `.vmsd` edits can make all snapshots inaccessible.
- If uncertain, stop and ask the user to confirm before writing.

---

## Scanning All VMs

To check every VM in the primary storage folder at once:

```bash
python3 "/mnt/c/Virual Machines/Snapshot_Fixer/tools/vmdk_repair.py" \
  "/mnt/c/Virual Machines" --scan-all
```

This is read-only. Review the summary, then target individual VMs with `--fix`.
