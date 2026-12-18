#!/usr/bin/env python3
"""Move each VM's cloud-init snippet files from a node's own storage to a shared storage, and report as JSON.

A VM's `cicustom` setting (user=local:snippets/user-data-101,...) names files on a storage. On a node's own
directory storage (such as "local", /var/lib/vz) the file exists only on the node that wrote it, so the VM can't be
started on another node after a migration. On a shared file storage (CephFS, NFS) every node sees the same file.

Runs as root on any one cluster node. For each VM (all, or those given with --vmids), for each cicustom file on a
non-shared directory storage:

  1. Finds the file on the online nodes (over the cluster's root SSH) and checks every copy is the same.
  2. Records the VM's cloud-init instance ID (cloudinit/dump type=meta); a VM whose data can't be read on its
     node (its file is missing there) is skipped.
  3. With --apply: writes the file, unchanged, under the same name to the target storage's snippets directory
     (never overwriting a different file), points cicustom at it, and has Proxmox apply the change and regenerate
     the cloud-init drive (PUT cloudinit; a running VM keeps running and reads the drive at its next boot).
  4. Checks the instance ID is unchanged, so cloud-init won't run its first-boot steps again. If it changed, it
     puts the old cicustom back, regenerates again, and stops.

A VM is skipped, and left as it was, when a copy differs between nodes, the file is missing everywhere, a file with
the same name but other contents is already on the target, or the VM has pending cloud-init changes (they would be
applied too). The old files are left in place; remove them once the VMs have started from the new ones.

Managed by Ansible (roles/cloudinit_snippets_move).

Output: {"local_node", "target", "vms": [{"vmid", "name", "node", "status", "old", "new", "action", "detail"}],
"errors": [...]}
"""
import argparse
import json
import os
import posixpath
import shlex
import socket
import subprocess
import sys

CICUSTOM_KEYS = ("user", "network", "meta", "vendor")
# Settings Proxmox applies when the cloud-init drive is regenerated; pending changes to them would change the drive.
CLOUDINIT_SETTINGS = ("cicustom", "ciuser", "cipassword", "citype", "ciupgrade", "sshkeys", "nameserver",
                      "searchdomain")


def describe(err):
    """A short message for a failed command: its exit status and stderr, not the whole command line."""
    if isinstance(err, subprocess.CalledProcessError):
        stderr = err.stderr or b""
        stderr = (stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr).strip()
        return f"exit {err.returncode}" + (f": {stderr}" if stderr else "")
    if isinstance(err, subprocess.TimeoutExpired):
        return f"timed out after {err.timeout}s"
    return str(err)


def pvesh(method, path, timeout, *extra):
    """Run `pvesh METHOD PATH` and return the parsed JSON (None for empty output)."""
    out = subprocess.run(
        ["pvesh", method, path, "--output-format", "json", *extra],
        capture_output=True, text=True, timeout=timeout, check=True,
    )
    text = out.stdout.strip()
    return json.loads(text) if text else None


def pvesh_set(path, timeout, *extra):
    """Run `pvesh set PATH`; its output is ignored (Proxmox may print lines such as "update VM 111: ...")."""
    subprocess.run(["pvesh", "set", path, *extra], capture_output=True, text=True, timeout=timeout, check=True)


class Nodes:
    """Runs shell commands on cluster nodes: locally on this node, over root SSH on the others."""

    def __init__(self, local, addresses, timeout):
        self.local = local
        self.addresses = addresses
        self.timeout = timeout

    def run(self, node, command, data=None):
        if node == self.local:
            argv = ["sh", "-c", command]
        else:
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", f"HostKeyAlias={node}"]
            # Proxmox VE keeps each node's host key here (PVE 8.1+); older versions use root's known_hosts.
            known_hosts = f"/etc/pve/nodes/{node}/ssh_known_hosts"
            if os.path.exists(known_hosts):
                argv += ["-o", f"UserKnownHostsFile={known_hosts}"]
            argv += [f"root@{self.addresses[node]}", command]
        return subprocess.run(argv, input=data, capture_output=True, timeout=self.timeout, check=True).stdout


def cicustom_parts(value):
    """'user=local:snippets/a,network=local:snippets/b' -> [('user', 'local:snippets/a'), ...] in order."""
    parts = []
    for part in str(value or "").split(","):
        key, sep, volid = part.partition("=")
        if sep:
            parts.append((key.strip(), volid.strip()))
    return parts


def sha256_of(nodes, node, path):
    out = nodes.run(node, f"[ -f {shlex.quote(path)} ] && sha256sum -- {shlex.quote(path)}; true").decode()
    return out.split()[0] if out.strip() else None


def instance_id(node, vmid, timeout):
    meta = pvesh("get", f"/nodes/{node}/qemu/{vmid}/cloudinit/dump", timeout, "--type", "meta")
    for line in str(meta or "").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "instance-id":
            return value.strip()
    raise RuntimeError("no instance-id in the cloud-init meta-data")


def write_file(nodes, data, path):
    """Write data to path on this node (shared storage), root 0600, through a temp file; never overwrite."""
    q = shlex.quote
    tmp = f"{path}.move-tmp"
    nodes.run(nodes.local,
              f"set -e; mkdir -p -- {q(posixpath.dirname(path))}; umask 077; cat > {q(tmp)}; "
              f"chmod 0600 -- {q(tmp)}; "
              f"if [ -e {q(path)} ]; then rm -f -- {q(tmp)}; echo 'exists' >&2; exit 3; fi; mv -- {q(tmp)} {q(path)}",
              data=data)


def set_cicustom(node, vmid, value, timeout):
    pvesh_set(f"/nodes/{node}/qemu/{vmid}/config", timeout, "--cicustom", value)
    # Applies pending cloud-init changes (a running VM gets cicustom as pending) and rebuilds the drive.
    pvesh_set(f"/nodes/{node}/qemu/{vmid}/cloudinit", timeout)


def plan_vm(vm, config, storages, target, nodes, online, timeout):
    """Work out the new cicustom value and the files to copy; raise ValueError with the reason to skip."""
    pending = pvesh("get", f"/nodes/{vm['node']}/qemu/{vm['vmid']}/pending", timeout) or []
    staged = [p["key"] for p in pending if "pending" in p or "delete" in p]
    staged = [k for k in staged if k in CLOUDINIT_SETTINGS or k.startswith("ipconfig")]
    if staged:
        raise ValueError(f"pending cloud-init changes ({', '.join(staged)}); apply or revert them first")

    new_parts, copies = [], []
    for key, volid in cicustom_parts(config.get("cicustom")):
        storage_id, sep, rel = volid.partition(":")
        storage = storages.get(storage_id)
        if key not in CICUSTOM_KEYS or not sep or storage is None or storage.get("shared") \
                or storage.get("type") != "dir" or not storage.get("path"):
            new_parts.append((key, volid))  # already shared, or not a file we move
            continue
        source_path = posixpath.normpath(posixpath.join(storage["path"], rel))
        hashes = {}
        for node in online:
            digest = sha256_of(nodes, node, source_path)
            if digest:
                hashes[node] = digest
        if not hashes:
            raise ValueError(f"{volid} is on no node")
        if len(set(hashes.values())) > 1:
            listed = ", ".join(f"{n}={h[:12]}" for n, h in sorted(hashes.items()))
            raise ValueError(f"{volid} differs between nodes ({listed}); run cloudinit_snippets_sync first")
        new_rel = "snippets/" + posixpath.basename(rel)
        target_path = posixpath.join(target["path"], new_rel)
        existing = sha256_of(nodes, nodes.local, target_path)
        digest = next(iter(hashes.values()))
        if existing and existing != digest:
            raise ValueError(f"{target['storage']}:{new_rel} already exists with other contents")
        source = vm["node"] if vm["node"] in hashes else sorted(hashes)[0]
        copies.append({"source": source, "source_path": source_path, "target_path": target_path,
                       "digest": digest, "exists": bool(existing)})
        new_parts.append((key, f"{target['storage']}:{new_rel}"))
    before = None
    if copies:
        try:
            before = instance_id(vm["node"], vm["vmid"], timeout)
        except (subprocess.SubprocessError, OSError, RuntimeError) as err:
            raise ValueError(f"can't read its cloud-init data on {vm['node']} ({describe(err)}); "
                             "if a file is missing there, run cloudinit_snippets_sync first") from err
    return ",".join(f"{k}={v}" for k, v in new_parts), copies, before


def main(result):
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True, help="shared file storage with snippets content, e.g. cephfs")
    parser.add_argument("--vmids", default="", help="comma-separated VM IDs (default: every VM)")
    parser.add_argument("--apply", action="store_true", help="move the files (default: report only)")
    parser.add_argument("--include-templates", action="store_true", help="also move VM templates' snippets")
    parser.add_argument("--timeout", type=int, default=120, help="seconds per command")
    args = parser.parse_args()
    only = {int(v) for v in args.vmids.replace(" ", "").split(",") if v}

    result["target"] = args.target

    def finish(code=0):
        print(json.dumps(result))
        return code

    try:
        status = pvesh("get", "/cluster/status", 60) or []
        storages = {s["storage"]: s for s in pvesh("get", "/storage", 60) or []}
        resources = pvesh("get", "/cluster/resources", 60, "--type", "vm") or []
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as err:
        result["errors"].append(f"pvesh: {describe(err)}")
        return finish(1)

    node_entries = [e for e in status if e.get("type") == "node"]
    local = next((e["name"] for e in node_entries if e.get("local")), socket.gethostname().split(".")[0])
    online = sorted(e["name"] for e in node_entries if e.get("online"))
    result["local_node"] = local
    nodes = Nodes(local, {e["name"]: e.get("ip", e["name"]) for e in node_entries}, args.timeout)

    target = storages.get(args.target)
    problem = None
    if target is None:
        problem = "no such storage"
    elif not target.get("shared") or not target.get("path"):
        problem = "not a shared file storage (CephFS, NFS, CIFS)"
    elif "snippets" not in str(target.get("content", "")).split(","):
        problem = (f"doesn't allow snippets; add it to its content, e.g. "
                   f"pvesm set {args.target} --content {target.get('content')},snippets")
    elif target.get("disable"):
        problem = "is disabled"
    elif not os.path.isdir(target["path"]):
        problem = f"{target['path']} is not mounted on {local}"
    if problem:
        result["errors"].append(f"target storage {args.target!r}: {problem}")
        return finish(1)

    stopped = False
    for res in sorted(resources, key=lambda r: r.get("vmid", 0)):
        if res.get("type") != "qemu" or (res.get("template") and not args.include_templates):
            continue
        if only and res.get("vmid") not in only:
            continue
        vm = {"vmid": res["vmid"], "name": res.get("name", ""), "node": res["node"], "status": res.get("status"),
              "old": "", "new": "", "action": "", "detail": ""}
        try:
            config = pvesh("get", f"/nodes/{vm['node']}/qemu/{vm['vmid']}/config", 30) or {}
        except (subprocess.SubprocessError, OSError, ValueError) as err:
            result["errors"].append(f"{vm['name']} ({vm['vmid']}): config: {describe(err)}")
            continue
        vm["old"] = config.get("cicustom", "")
        if not vm["old"]:
            continue
        if vm["node"] not in online:
            vm.update(action="skipped", detail=f"its node {vm['node']} is offline")
            result["vms"].append(vm)
            continue
        try:
            vm["new"], copies, before = plan_vm(vm, config, storages, target, nodes, online, args.timeout)
        except ValueError as err:
            vm.update(action="skipped", detail=str(err))
            result["vms"].append(vm)
            continue
        except (subprocess.SubprocessError, OSError) as err:
            vm.update(action="error", detail=describe(err))
            result["errors"].append(f"{vm['name']} ({vm['vmid']}): {describe(err)}")
            result["vms"].append(vm)
            continue
        if not copies:
            continue  # nothing on a node's own storage
        if stopped:
            vm.update(action="not started", detail="stopped after an earlier failure")
            result["vms"].append(vm)
            continue
        if not args.apply:
            vm.update(action="would move", detail=f"{vm['old']} -> {vm['new']} (instance ID {before})")
            result["vms"].append(vm)
            continue

        step = "copying"
        try:
            for c in copies:
                if c["exists"]:
                    continue
                step = f"copying {c['source_path']} from {c['source']}"
                data = nodes.run(c["source"], f"cat -- {shlex.quote(c['source_path'])}")
                write_file(nodes, data, c["target_path"])
                if sha256_of(nodes, nodes.local, c["target_path"]) != c["digest"]:
                    raise RuntimeError(f"checksum of {c['target_path']} doesn't match")
            step = "changing cicustom"
            set_cicustom(vm["node"], vm["vmid"], vm["new"], args.timeout)
            step = "reading the new instance ID"
            after = instance_id(vm["node"], vm["vmid"], args.timeout)
        except Exception as err:  # noqa: BLE001 - whatever failed, put cicustom back and stop
            vm.update(action="error", detail=f"{step}: {describe(err)}")
            result["errors"].append(f"{vm['name']} ({vm['vmid']}): {step}: {describe(err)}")
            if step in ("changing cicustom", "reading the new instance ID"):
                try:
                    set_cicustom(vm["node"], vm["vmid"], vm["old"], args.timeout)
                    vm["detail"] += "; cicustom put back"
                except (subprocess.SubprocessError, OSError) as err2:
                    result["errors"].append(f"{vm['name']} ({vm['vmid']}): putting cicustom back: {describe(err2)}")
            stopped = True
            result["vms"].append(vm)
            continue

        if after != before:
            try:
                set_cicustom(vm["node"], vm["vmid"], vm["old"], args.timeout)
                restored = "cicustom put back"
            except (subprocess.SubprocessError, OSError) as err:
                restored = f"putting cicustom back failed: {describe(err)}"
            vm.update(action="error", detail=f"instance ID changed ({before} -> {after}); {restored}")
            result["errors"].append(f"{vm['name']} ({vm['vmid']}): {vm['detail']}")
            stopped = True
        else:
            vm.update(action="moved", detail=f"{vm['old']} -> {vm['new']} (instance ID {before} unchanged)")
        result["vms"].append(vm)

    return finish(0)


def run():
    """main(), but an unexpected crash still prints a JSON report (the playbook reads only stdout)."""
    result = {"local_node": "", "target": "", "vms": [], "errors": []}
    try:
        return main(result)
    except Exception as err:  # noqa: BLE001 - report anything (with the VMs done so far), not a bare traceback
        import traceback
        result["errors"] += [f"unexpected error: {err!r}", traceback.format_exc()]
        print(json.dumps(result))
        return 1


if __name__ == "__main__":
    sys.exit(run())
