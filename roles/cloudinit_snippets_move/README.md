# cloudinit_snippets_move

Moves each Proxmox VM's cloud-init snippet files from a node's own storage (such as `local`) to a shared file
storage (CephFS, NFS or CIFS), so every node sees them and a migrated VM still starts. Each VM keeps its cloud-init
instance ID, so cloud-init doesn't run its first-boot steps again. By default it only reports; set
`cloudinit_snippets_move_apply: true` to move.

Run it with [playbook_cloudinit_snippets_move.yml](../../playbook_cloudinit_snippets_move.yml).

## Why

proxmox-deploy gives each Linux VM a `cicustom` setting such as `user=local:snippets/user-data-104`, a file on the
node the VM was created on. After a migration, the VM's next full start fails with
`volume 'local:snippets/user-data-104' does not exist`. [cloudinit_snippets_sync](../cloudinit_snippets_sync/README.md)
copies the files to every node; this role ends the need for copies by moving them to storage all nodes share.

Disk-only storages such as Ceph RBD can't hold snippet files: Proxmox needs a file storage with the "snippets"
content type. On a Ceph cluster, use CephFS.

## What it does

[files/move_snippets.py](files/move_snippets.py) runs as root on one node (the first host in the play). For each VM
(or those in `cloudinit_snippets_move_vmids`) with `cicustom` files on a node's own directory storage:

1. Finds each file on the online nodes, over the cluster's root SSH, and checks every copy is the same.
2. Reads the VM's current instance ID from Proxmox (`cloudinit/dump`, type `meta`).
3. With apply:
   - writes the file, unchanged and under the same name, to `<target>/snippets/`: root, mode `0600`, through a
     temporary file, checksum verified. It never overwrites a different file;
   - points `cicustom` at it (for example `user=cephfs:snippets/user-data-104`), keeping any other entries;
   - has Proxmox apply the change and regenerate the cloud-init drive (the "Regenerate Image" button). A running
     VM keeps running and reads the new drive at its next boot; the drive's contents are the same.
4. Reads the instance ID again. If it changed, it puts the old `cicustom` back, regenerates the drive again, and
   stops: the remaining VMs are listed as "not started".

Proxmox derives the instance ID from the cloud-init data, not from the file's location, so an unchanged file keeps
it. The check in step 4 makes sure of that on your Proxmox version.

A VM is **skipped**, and left as it was, when:

- its file differs between nodes, or no node has it;
- its file is missing on the node it runs on, so Proxmox can't read its current data (run
  `cloudinit_snippets_sync` first);
- a file with the same name but other contents is already on the target;
- it has pending cloud-init changes (they would be applied with the move); apply or revert them first;
- its node is offline.

The old files stay where they were. Remove them once the VMs have started from the new location;
`cloudinit_snippets_sync` lists them as unreferenced.

## Procedure

1. Make sure every node has each VM's file: run `playbook_cloudinit_snippets_sync.yml` with apply.
2. Allow snippets on the target storage, keeping its current content types, for example:
   `pvesm set cephfs --content iso,vztmpl,backup,snippets` (Datacenter > Storage > cephfs > Content in the web UI).
3. Run this playbook in report mode and review the list.
4. Move one VM: apply with `cloudinit_snippets_move_vmids: [<vmid>]`. Then stop and start it from Proxmox (a full
   start, which rebuilds the cloud-init drive) and check inside the guest that cloud-init saw the same instance:
   `sudo cat /var/lib/cloud/data/previous-instance-id /var/lib/cloud/data/instance-id` shows the same ID twice.
5. Apply to the rest (empty `cloudinit_snippets_move_vmids`). Re-runs skip VMs already moved.
6. Remove the old files from each node's snippets directory.

## Output

One line per VM with a file to move: `would move` / `moved` (old and new `cicustom`, and the instance ID),
`skipped` (why), `error` or `not started`. The apply run marks the host "changed" when it moved a VM, and fails
when a move failed or the target storage can't be used.

## Variables

| Variable | Default | Description |
| --- | --- | --- |
| `cloudinit_snippets_move_apply` | `false` | `false` reports only; `true` moves. Check mode (`--check`) never moves. |
| `cloudinit_snippets_move_target` | `cephfs` | Shared file storage to move to; its content must include `snippets`. |
| `cloudinit_snippets_move_vmids` | `[]` | VM IDs to move: a list, one number (`111`) or a string (`"111,112"`); empty: every VM. |
| `cloudinit_snippets_move_include_templates` | `false` | Also move VM templates' snippet files. |
| `cloudinit_snippets_move_timeout` | `120` | Seconds allowed for each Proxmox API call or command on a node. |

## Requirements

- SSH to one node of each Proxmox cluster as `root` (the `proxmox` inventory group).
- The cluster's root SSH between nodes, which every Proxmox VE cluster sets up when nodes join.
- Proxmox VE 7.3 or later (regenerating the cloud-init drive through the API).
