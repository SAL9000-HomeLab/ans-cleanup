#!/usr/bin/env python3
"""Make each VM's cloud-init snippet files present on every node of the Proxmox cluster, and report as JSON.

A VM's `cicustom` setting (user=local:snippets/user-data-101,...) names files on a storage. When that storage is a
node's own directory (such as "local", /var/lib/vz), the file exists only on the node that wrote it. Migration
doesn't copy it, so after a VM moves, its next full start (Start, Reboot or Shutdown+Start in Proxmox) fails with
"volume 'local:snippets/...' does not exist". A reboot from inside the guest is not affected.

Runs as root on any one cluster node. It reads the VMs and storages with pvesh, checks every online node for each
referenced file (over the cluster's own root SSH between nodes), and with --apply copies a missing file from a node
that has it. It never overwrites a file: when nodes hold different contents under the same name, that file is
reported as a conflict and left alone. Copies are written as root, mode 0600, through a temporary file.

Snippets on shared storage (CephFS, NFS, ...) are already on every node and are skipped. Files in the snippets
directories that no VM references are listed as "unreferenced", never copied or deleted.

Managed by Ansible (roles/cloudinit_snippets_sync).

Output: {"local_node", "nodes", "offline_nodes", "files": [{"file", "vms", "hashes", "action", "detail", ...}],
"unreferenced": [{"node", "file"}], "errors": [...]}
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


def pvesh(path, timeout, *extra):
    """Run `pvesh get PATH` and return the parsed JSON."""
    out = subprocess.run(
        ["pvesh", "get", path, "--output-format", "json", *extra],
        capture_output=True, text=True, timeout=timeout, check=True,
    )
    return json.loads(out.stdout or "null")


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


def describe(err):
    """A short message for a failed command: its exit status and stderr, not the whole command line."""
    if isinstance(err, subprocess.CalledProcessError):
        stderr = (err.stderr or b"").decode(errors="replace").strip()
        return f"exit {err.returncode}" + (f": {stderr}" if stderr else "")
    if isinstance(err, subprocess.TimeoutExpired):
        return f"timed out after {err.timeout}s"
    return str(err)


def cicustom_volumes(value):
    """'user=local:snippets/a,network=local:snippets/b' -> [('user', 'local', 'snippets/a'), ...]"""
    found = []
    for part in str(value or "").split(","):
        key, _, volid = part.partition("=")
        storage, sep, rel = volid.partition(":")
        if key.strip() in CICUSTOM_KEYS and sep and storage and rel:
            found.append((key.strip(), storage.strip(), rel.strip()))
    return found


def hashes_on(nodes, node, paths):
    """{path: sha256} for the paths that exist on the node."""
    script = "for f in " + " ".join(shlex.quote(p) for p in paths) + "; do " \
             '[ -f "$f" ] && sha256sum -- "$f"; done; true'
    found = {}
    for line in nodes.run(node, script).decode().splitlines():
        digest, _, path = line.partition("  ")
        if path:
            found[path] = digest
    return found


def list_dir(nodes, node, directory):
    script = f"[ -d {shlex.quote(directory)} ] && find {shlex.quote(directory)} -maxdepth 1 -type f; true"
    return [line for line in nodes.run(node, script).decode().splitlines() if line]


def copy(nodes, path, source, target, digest):
    data = nodes.run(source, f"cat -- {shlex.quote(path)}")
    tmp = f"{path}.sync-tmp"
    q = shlex.quote
    nodes.run(target,
              f"set -e; mkdir -p -- {q(posixpath.dirname(path))}; umask 077; cat > {q(tmp)}; "
              f"chown root:root -- {q(tmp)}; chmod 0600 -- {q(tmp)}; "
              f"if [ -e {q(path)} ]; then rm -f -- {q(tmp)}; echo exists >&2; exit 3; fi; mv -- {q(tmp)} {q(path)}",
              data=data)
    copied = hashes_on(nodes, target, [path]).get(path)
    if copied != digest:
        raise RuntimeError(f"checksum on {target} is {copied}, expected {digest}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="copy missing files (default: report only)")
    parser.add_argument("--include-templates", action="store_true", help="also VM templates' snippets")
    parser.add_argument("--timeout", type=int, default=60, help="seconds per command")
    args = parser.parse_args()

    result = {"local_node": "", "nodes": [], "offline_nodes": [], "files": [], "unreferenced": [], "errors": []}
    try:
        status = pvesh("/cluster/status", 60) or []
        storages = {s["storage"]: s for s in pvesh("/storage", 60) or []}
        resources = pvesh("/cluster/resources", 60, "--type", "vm") or []
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as err:
        result["errors"].append(f"pvesh: {describe(err)}")
        print(json.dumps(result))
        return 1

    node_entries = [e for e in status if e.get("type") == "node"]
    local = next((e["name"] for e in node_entries if e.get("local")), socket.gethostname().split(".")[0])
    online = sorted(e["name"] for e in node_entries if e.get("online"))
    result.update(local_node=local, nodes=online,
                  offline_nodes=sorted(e["name"] for e in node_entries if not e.get("online")))
    nodes = Nodes(local, {e["name"]: e.get("ip", e["name"]) for e in node_entries}, args.timeout)

    # path -> {"file": volid, "vms": [...], "current_nodes": [...]}, for node-local directory storages only.
    referenced = {}
    snippet_dirs = set()
    for res in sorted(resources, key=lambda r: r.get("vmid", 0)):
        if res.get("type") != "qemu" or (res.get("template") and not args.include_templates):
            continue
        label = f"{res.get('name', '')} ({res.get('vmid')})"
        try:
            config = pvesh(f"/nodes/{res['node']}/qemu/{res['vmid']}/config", 30) or {}
        except (subprocess.SubprocessError, OSError, ValueError) as err:
            result["errors"].append(f"{label}: config: {describe(err)}")
            continue
        for key, storage_id, rel in cicustom_volumes(config.get("cicustom")):
            volid = f"{storage_id}:{rel}"
            storage = storages.get(storage_id)
            if storage is None:
                result["errors"].append(f"{label}: cicustom {key}={volid}: no storage {storage_id!r}")
                continue
            if storage.get("shared") or storage.get("type") != "dir" or not storage.get("path"):
                continue  # shared storage: every node already sees it
            path = posixpath.normpath(posixpath.join(storage["path"], rel))
            entry = referenced.setdefault(path, {"file": volid, "path": path, "vms": [], "current_nodes": []})
            entry["vms"].append(label)
            entry["current_nodes"].append(res["node"])
            snippet_dirs.add(posixpath.dirname(path))

    present = {}
    for node in online:
        try:
            present[node] = hashes_on(nodes, node, sorted(referenced)) if referenced else {}
            for directory in sorted(snippet_dirs):
                for path in list_dir(nodes, node, directory):
                    if path not in referenced and not path.endswith(".sync-tmp"):
                        result["unreferenced"].append({"node": node, "file": path})
        except (subprocess.SubprocessError, OSError) as err:
            result["errors"].append(f"{node}: cannot check files: {describe(err)}")
    reachable = [n for n in online if n in present]

    for path in sorted(referenced):
        entry = referenced[path]
        hashes = {n: present[n][path] for n in reachable if path in present[n]}
        entry["hashes"] = hashes
        entry["missing_on"] = [n for n in reachable if n not in hashes]
        if not hashes:
            entry["action"] = "missing everywhere"
        elif len(set(hashes.values())) > 1:
            entry["action"] = "conflict"
        elif not entry["missing_on"]:
            entry["action"] = "in sync"
        else:
            # Prefer a node a VM runs on: that's the copy the VM last started with.
            source = next((n for n in entry["current_nodes"] if n in hashes), sorted(hashes)[0])
            entry["source"] = source
            entry["action"] = "copy" if args.apply else "would copy"
            if args.apply:
                entry["copied_to"] = []
                for target in entry["missing_on"]:
                    try:
                        copy(nodes, path, source, target, hashes[source])
                        entry["copied_to"].append(target)
                    except (subprocess.SubprocessError, OSError, RuntimeError) as err:
                        result["errors"].append(f"{entry['file']}: copy {source} -> {target}: {describe(err)}")
        del entry["current_nodes"]
        entry["detail"] = entry["action"]
        if entry["action"] in ("copy", "would copy"):
            entry["detail"] += f" from {entry['source']} to {', '.join(entry.get('copied_to', entry['missing_on']))}"
        elif entry["action"] == "conflict":
            entry["detail"] += " (different contents, sha256): " + ", ".join(
                f"{n}={h[:12]}" for n, h in sorted(hashes.items()))
        result["files"].append(entry)

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
