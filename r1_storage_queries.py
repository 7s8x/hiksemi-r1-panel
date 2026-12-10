"""Read-only storage queries; scheduling and freshness belong to the collector."""
from __future__ import annotations
from r1_site_config import SITE
import time
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess

from r1_command_metrics import run_command


CONFIG_PATH = Path("/var/lib/r1-panel/storage-usage.json")
PVE_STORAGE_CONFIG = Path("/etc/pve/storage.cfg")
STORAGE_RRD = 'print encode_json(PVE::RRD::create_rrd_data(shift @ARGV, "hour", "AVERAGE"));'


def disk_generation(disks, by_id_root=Path("/dev/disk/by-id"), block_root=Path("/sys/block")):
    """A reused /dev/sdX name must not reuse the previous disk's cached capacity."""
    values = []
    for label, disk in disks:
        if disk is None:
            values.append((label, None, None))
            continue
        try:
            target = (by_id_root / disk).resolve(strict=True)
            sequence = (block_root / target.name / "diskseq").read_text().strip()
            if not sequence.isdecimal():
                return None
        except (OSError, RuntimeError):
            return None
        values.append((label, disk, sequence))
    return tuple(values)


def _run(args, timeout, *, label):
    try:
        result = run_command(label, args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout


def _config():
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        host = str(ipaddress.ip_address(config["host"]))
        user = config["user"]
        vmid = config["vmid"]
        port = config.get("port", 22)
        identity = Path(config["identity_file"])
        known_hosts = Path(config["known_hosts_file"])
        if (not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or
                not isinstance(vmid, int) or not 100 <= vmid <= 999999 or
                not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535 or
                not identity.is_absolute() or not known_hosts.is_absolute() or
                not identity.is_file() or not known_hosts.is_file()):
            return None
        return host, user, vmid, identity, known_hosts, port
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _guest_ssh_command(config):
    host, user, _, identity, known_hosts, port = config
    args = [
        "ssh", "-i", str(identity), "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "ConnectTimeout=3", "-o", "UpdateHostKeys=no",
        "-o", "ClearAllForwardings=yes", "-o", "PasswordAuthentication=no",
    ]
    if port != 22:
        # Keep matching the already pinned hostname when SSH moves ports.
        args += ["-p", str(port), "-o", f"HostKeyAlias={host}"]
    return args + ["-T", f"{user}@{host}", "r1-usage"]


def _host_sata(config):
    """Resolve VM SATA slots to current physical block devices."""
    output = _run(["qm", "config", str(config[2])], 4, label="qm_config")
    result = {}
    for line in output.splitlines():
        match = re.match(r"^sata([0-9]+):\s+(/dev/[^,\s]+)", line)
        if not match:
            continue
        slot = int(match.group(1))
        try:
            target = Path(match.group(2)).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if target.name.startswith("sd"):
            result[target] = slot
    return result


def _map_guest_to_bays(disks, host_slots, guest, by_id_root=Path("/dev/disk/by-id")):
    mapped = [None] * len(disks)
    for index, (_, disk) in enumerate(disks):
        if not disk:
            continue
        path = by_id_root / disk
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        host_slot = host_slots.get(target)
        # Synology numbers VM100 SATA buses from 1 while PVE numbers from 0.
        if host_slot is not None:
            mapped[index] = guest.get(host_slot + 1)
    return mapped


def _rrd_capacity(output):
    samples = json.loads(output)
    if not isinstance(samples, list):
        raise ValueError("invalid RRD response")
    sample = next(row for row in reversed(samples)
                  if row.get("total") and row.get("used") is not None)
    size, occupied = int(sample["total"]), int(sample["used"])
    age = time.time() - int(sample["time"])
    if size <= 0 or not 0 <= age <= 300 or not 0 <= occupied <= size:
        raise ValueError("invalid or stale RRD sample")
    return size, occupied, size - occupied


INVALID_RRD = (ValueError, TypeError, KeyError, AttributeError, StopIteration, OverflowError)


def _direct_storage_rrd(name):
    output = _run(["perl", "-MPVE::RRD", "-MJSON::PP=encode_json", "-e", STORAGE_RRD,
                   "--", f"pve-storage-9.0/{SITE.node}/{name}"], 4,
                  label="pve_storage_rrd_direct")
    return _rrd_capacity(output)


def _read_storage_rrd(path, name, *, direct):
    if direct:
        try:
            return _direct_storage_rrd(name)
        except INVALID_RRD:
            # Keep the installed API as a compatibility path across PVE versions.
            pass
    output = _run(["pvesh", "get", f"{path}/{name}/rrddata",
                   "--timeframe", "hour", "--cf", "AVERAGE",
                   "--output-format", "json"], 4, label="pvesh_storage_rrd")
    try:
        return _rrd_capacity(output)
    except INVALID_RRD as error:
        print(f"web_nvme_rrd_error={name}:{type(error).__name__}:bytes={len(output)}", flush=True)
        return None


def _local_directory():
    """Recognize the verified storage pair; defer other configurations to PVE."""
    if set(SITE.stores) != {"local", "local-lvm"} or SITE.node != socket.gethostname().split(".")[0]:
        raise ValueError("not a supported local storage pair")
    stores = {}
    current = None
    with PVE_STORAGE_CONFIG.open(encoding="utf-8") as stream:
        for line in stream:
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            if not line[0].isspace():
                header = re.fullmatch(r"([\w-]+):\s+([\w.-]+)", value, re.ASCII)
                if not header:
                    raise ValueError("invalid storage section")
                kind, name = header.groups()
                current = None
                if name in SITE.stores:
                    if name in stores:
                        raise ValueError("duplicate storage section")
                    current = {}
                    stores[name] = (kind, current)
            elif current is not None:
                key, entry = value.split(maxsplit=1)
                if key in current:
                    raise ValueError("duplicate storage property")
                current[key] = entry

    for name, expected, required in (("local", "dir", {"path"}),
                                     ("local-lvm", "lvmthin", {"vgname", "thinpool"})):
        kind, options = stores[name]
        if (kind != expected or not required <= options.keys()
                or options.keys() - (required | {"content", "disable", "nodes"})
                or options.get("disable", "0") != "0"):
            raise ValueError("unsupported storage configuration")
        if "nodes" in options and SITE.node not in re.split(r"[,\s]+", options["nodes"]):
            raise ValueError("storage unavailable on this node")

    directory = Path(stores["local"][1]["path"])
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("invalid storage directory")
    pool = stores["local-lvm"][1]
    if any(not re.fullmatch(r"[A-Za-z0-9_+.][A-Za-z0-9_+.-]*", pool[key])
           for key in ("vgname", "thinpool")):
        raise ValueError("invalid thin-pool configuration")
    return directory


def _directory_capacity(directory):
    info = os.statvfs(directory)
    if (info.f_frsize <= 0 or info.f_blocks <= 0
            or not 0 <= info.f_bavail <= info.f_bfree <= info.f_blocks):
        raise ValueError("invalid filesystem capacity")
    return (info.f_blocks * info.f_frsize, (info.f_blocks - info.f_bfree) * info.f_frsize,
            info.f_bavail * info.f_frsize)


def nvme_capacity():
    if not SITE.stores:
        return None
    try:
        size, used, available = _directory_capacity(_local_directory())
    except (OSError, ValueError, KeyError):
        return _pvesh_nvme_capacity()
    try:
        pool_size, pool_used, pool_available = _direct_storage_rrd("local-lvm")
    except INVALID_RRD:
        return _pvesh_nvme_capacity(try_direct=False)
    used += pool_used
    return used, available + pool_available, round(100 * used / (size + pool_size))


def _pvesh_nvme_capacity(*, try_direct=True):
    path = f"/nodes/{SITE.node}/storage"
    output = _run(["pvesh", "get", path, "--output-format", "json"], 4,
                  label="pvesh_storage_list")
    try:
        records = json.loads(output)
    except ValueError:
        records = []
    rows = {}
    for record in records if isinstance(records, list) else []:
        if isinstance(record, dict) and isinstance(name := record.get("storage"), str):
            rows[name] = record if name not in rows else {}

    total = used = available = 0
    for name in SITE.stores:
        record = rows.get(name, {})
        if record.get("enabled") == 0:
            return None
        try:
            size, occupied, free = (int(record[key]) for key in ("total", "used", "avail"))
            if record.get("active") == 0 or size <= 0 or not 0 <= occupied <= size or not 0 <= free <= size:
                raise ValueError("invalid storage status")
        except (ValueError, TypeError, KeyError, OverflowError):
            fallback = _read_storage_rrd(
                path, name, direct=try_direct and name == "local-lvm" and record.get("type") == "lvmthin",
            )
            if fallback is None:
                return None
            size, occupied, free = fallback
        total += size
        used += occupied
        available += free
    return (used, available, round(100 * used / total)) if total > 0 else None


def guest_capacity(config):
    output = _run(_guest_ssh_command(config), 6, label="ssh_dsm_capacity")
    result = {}
    for line in output.splitlines():
        match = re.fullmatch(r"CAPACITY\s+([0-9]+)\s+([0-9]{1,3})\s+([0-9]+)\s+([0-9]+)\s+([0-9]+)", line.strip())
        if not match:
            continue
        slot, percent, total_kib, used_kib, free_kib = map(int, match.groups())
        if (1 <= slot <= 32 and 0 <= percent <= 100 and total_kib > 0
                and 0 <= used_kib <= total_kib and 0 <= free_kib <= total_kib
                and used_kib + free_kib <= total_kib):
            result[slot] = (used_kib * 1024, free_kib * 1024, percent)
    return result


def bay_capacities(disks):
    """Query only the optional DSM source and map verified host SATA slots."""
    config = _config()
    if not config:
        return [None] * len(disks)
    guest = guest_capacity(config)
    return _map_guest_to_bays(disks, _host_sata(config), guest)
