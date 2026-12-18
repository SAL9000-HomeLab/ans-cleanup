# cloudinit_snippets_sync

Copies each Proxmox VM's cloud-init snippet files to every node of the cluster, so a VM that was migrated can still
be started. By default it only reports; set `cloudinit_snippets_sync_apply: true` to copy.

Run it with [playbook_cloudinit_snippets_sync.yml](../../playbook_cloudinit_snippets_sync.yml).

## The problem it fixes

proxmox-deploy gives each Linux VM a `cicustom` setting such as `user=local:snippets/user-data-104`. The file
is on the `local` storage (`/var/lib/vz/snippets/`) of the node the VM was created on, and nowhere else.
Migration (by hand, by HA or by a load balancer) moves the VM but not the file. A running VM doesn't need it,
but on the VM's next full start (Start, Reboot or Shutdown then Start in Proxmox), Proxmox rebuilds the
cloud-init drive and fails with:

```text
TASK ERROR: volume 'local:snippets/user-data-104' does not exist
```

A reboot from inside the guest keeps the same QEMU process and isn't affected.

Copying the **existing** file is the safe fix. Proxmox derives the cloud-init instance ID from the data, so
a file with different contents (such as one rendered again by proxmox-deploy) gives the VM a new instance ID,
and cloud-init then runs its first-boot steps again on the next start.

## What it does

[files/sync_snippets.py](files/sync_snippets.py) runs as root on one node (the first host in the play):

1. Reads the cluster's nodes, storages and VMs with `pvesh`, and each VM's `cicustom` setting (user, network,
   meta and vendor files).
2. Keeps only files on a node's own directory storage, such as `local`. Files on shared storage (CephFS, NFS)
   are already on every node and are skipped, as are VM templates (unless
   `cloudinit_snippets_sync_include_templates`) and containers.
3. Checks each online node for each file and its SHA-256, over the cluster's own root SSH between nodes (the
   same access Proxmox uses for migration).
4. For each file:
   - **in sync:** on every node with the same contents. Nothing to do.
   - **copy / would copy:** some nodes lack it. Copied from a node that has it, preferring the node the VM runs
     on, to every node that lacks it: written as root, mode `0600`, through a temporary file, then checked.
   - **conflict:** nodes hold different contents under that name. Left alone; decide which copy is right (the
     one on the node the VM last started on, usually) and fix it by hand.
   - **missing everywhere:** no node has it. The VM can't start until the file is restored or its `cicustom`
     setting changed.

It never overwrites or deletes a file. Files in the snippets directories that no VM references are listed as
unreferenced, for you to review; a leftover `user-data-<vmid>` would be picked up by a future VM that reuses the
ID, so delete those that belong to removed VMs. Offline nodes are listed and skipped: run it again once they're
back. Re-runs change nothing once every file is in sync.

## Output

One line per file that isn't on every node, then a summary: nodes checked, offline nodes, files already in
sync, files copied (or to copy), conflicts, files missing everywhere, unreferenced files and errors. The apply
run marks the host "changed" when it copied something, and fails when a node couldn't be checked or a copy
failed.

## Variables

| Variable | Default | Description |
| --- | --- | --- |
| `cloudinit_snippets_sync_apply` | `false` | `false` reports only; `true` copies. Check mode (`--check`) never copies. |
| `cloudinit_snippets_sync_include_templates` | `false` | Also check VM templates' snippet files. |
| `cloudinit_snippets_sync_timeout` | `60` | Seconds allowed for each command on a node. |

## Requirements

- SSH to one node of each Proxmox cluster as `root` (the `proxmox` inventory group, as for `netbox_ip_sync`).
- The cluster's root SSH between nodes, which every Proxmox VE cluster sets up when nodes join.
- Python 3 and `pvesh` on the node (both part of Proxmox VE).

## Longer term

This keeps every node's copy in step, but proxmox-deploy still writes new snippet files to one node only. Moving
the snippet files to storage every node shares (CephFS or NFS with the "snippets" content type) removes the need
for copies.
