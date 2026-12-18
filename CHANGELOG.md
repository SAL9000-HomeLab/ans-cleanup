# Changelog

All notable changes to this project are documented here. Releases are cut by
pushing a `vX.Y.Z` tag; the release workflow publishes the matching section.

## [Unreleased]

- Fixed: `cloudinit_snippets_move` with `cloudinit_snippets_move_apply: true` failed with "from_json failed: Expecting
  value" after changing the first VM's `cicustom`, before rebuilding its cloud-init drive: `pvesh set` prints text
  (such as "update VM 111: ...") that the script read as JSON. It no longer reads `pvesh set` output; any error
  during a move puts the old `cicustom` back; an unexpected error still ends in a report; and the role finds the
  report even when other output comes before it.
- Fixed: `cloudinit_snippets_move_vmids` given as one number (`cloudinit_snippets_move_vmids: 111`) failed with
  "'_AnsibleTaggedInt' object is not iterable". It now takes a list, one number or a string such as `"111,112"`,
  and stops with a clear message when an entry isn't a number.
- Added: `cloudinit_snippets_move` role and `playbook_cloudinit_snippets_move.yml`: moves each Proxmox VM's
  cloud-init snippet files from a node's own storage to a shared file storage (`cloudinit_snippets_move_target`,
  default `cephfs`) and points `cicustom` at them, checking that each VM's cloud-init instance ID stays the same
  (otherwise it puts the old setting back and stops). Report only unless `cloudinit_snippets_move_apply: true`;
  `cloudinit_snippets_move_vmids` limits it to some VMs.
- Added: `cloudinit_snippets_sync` role and `playbook_cloudinit_snippets_sync.yml`: copies each Proxmox VM's
  cloud-init snippet files (`cicustom` on a node's own storage, such as `local:snippets/user-data-<vmid>`) to every
  node, so a VM still starts after it was migrated (it failed with "volume 'local:snippets/...' does not exist").
  Never overwrites a file; reports conflicts, files missing everywhere and unreferenced files. Report only unless
  `cloudinit_snippets_sync_apply: true`.
- Added: `grow_root_fs` role and `playbook_grow_root_fs.yml`: grows each Linux VM's root partition, LVM physical
  and logical volume, and XFS or ext4 filesystem into all the space on its virtual disk (for Rocky VMs whose
  disk proxmox-deploy enlarged but whose LVM root stayed at the template's size). Report only unless
  `grow_root_fs_apply: true`.
- Changed: Synced the shared files from `ans-template`: `.gitignore` also ignores `.ansible/` and Molecule state,
  yamllint and ansible-lint skip `.ansible/`, and `.vscode/cspell.json` is shared, with this repository's words in
  `.vscode/project-words.txt`.
- Added: `netbox_ip_sync` role and `playbook_netbox_ip_sync.yml`: records every Proxmox VM's IP address in
  NetBox (static cloud-init address, else the guest agent's). Creates missing records, fills in empty fields,
  reports conflicts; report only unless `netbox_ip_sync_apply: true`. `dns_name` comes from the address's
  reverse DNS name, else `netbox_ip_sync_fallback_domain`.
- Changed: Ansible CI runs on pull requests only, no longer on pushes to `main` (synced from ans-template).
