"""Read-only comparison of a trusted distribution with systemd and procfs."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

from r1_site_config import load_site

ROOT = Path(__file__).resolve().parent
UNITS = {
    "r1-panel.service": "r1_panel_next.py",
    "r1-collector.service": "r1_collection.py",
    "r1-fan-curve.service": "r1_fan_curve.py",
    "r1-web.service": "r1_web.py",
    "r1-web-control.service": "r1_web_control.py",
    "r1-fan-write@audit.service": "r1_fan_write.py",
    "r1-web-control.socket": None,
    "r1-fan-write.socket": None,
}
PROPERTIES = ("Id,FragmentPath,DropInPaths,LoadState,UnitFileState,ActiveState,SubState,"
              "NeedDaemonReload,MainPID,NRestarts,InvocationID,ExecStart,EnvironmentFiles,User")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest(root):
    names = json.loads((root / "release-files.json").read_text())
    lines = (root / "SHA256SUMS.txt").read_text().splitlines()
    if not isinstance(names, list) or not names or len(names) != len(lines):
        raise ValueError("incomplete manifest")
    result = {}
    for name, line in zip(names, lines):
        sha, _, recorded = line.partition("  ")
        if (not isinstance(name, str) or recorded != name or name in result
                or not re.fullmatch("[0-9a-f]{64}", sha)
                or Path(name).is_absolute() or ".." in Path(name).parts):
            raise ValueError("bad manifest")
        path = root / name
        if path.resolve() != path or not path.is_file() or digest(path) != sha:
            raise ValueError("distribution mismatch")
        result[name] = sha
    return result


def show(unit):
    data = subprocess.run(["systemctl", "show", "--no-pager", "-p", PROPERTIES, unit],
                          capture_output=True, text=True, check=True, timeout=5)
    return dict(line.split("=", 1) for line in data.stdout.splitlines() if "=" in line)


def inspect_unit(unit, props, expected, *, proc=Path("/proc"), units=Path("/etc/systemd/system")):
    # Never echo ExecStart, process arguments or environment values.
    template = unit.replace("@audit.", "@.")
    fragment = units / template
    errors = []
    if (props.get("Id") != unit or props.get("LoadState") != "loaded"
            or props.get("FragmentPath") != str(fragment) or not fragment.is_file()
            or fragment.is_symlink()):
        errors.append("fragment")
    if props.get("DropInPaths") or any((units / (n + ".d")).exists() for n in {unit, template}):
        errors.append("drop_ins")
    if props.get("NeedDaemonReload") != "no":
        errors.append("reload")
    idle = unit in ("r1-web-control.service", "r1-fan-write@audit.service")
    active = props.get("ActiveState") == "active"
    if not active and not (idle and props.get("ActiveState") == "inactive"):
        errors.append("state")
    if unit == "r1-web.service" and props.get("User") != "r1-web":
        errors.append("web_user")
    script = UNITS[unit]
    if script:
        argv = props.get("ExecStart", "").partition("argv[]=")[2].partition(" ;")[0].split()
        paths = [Path(s) for s in argv if s.startswith("/") and s.endswith(".py")]
        if len(paths) != 1 or paths[0].name != script or digest(paths[0]) != expected[script]:
            errors.append("entry")
        if active:
            pid = int(props["MainPID"])
            if pid <= 0:
                errors.append("pid")
            else:
                args = (proc / str(pid) / "cmdline").read_bytes().decode().split("\0")
                running = [Path(s) for s in args if s.startswith("/") and s.endswith(".py")]
                if len(running) != 1 or running != paths or digest(running[0]) != expected[script]:
                    errors.append("process")
    return {"errors": errors, **{key: props.get(key) for key in (
        "UnitFileState", "ActiveState", "SubState", "MainPID", "NRestarts", "InvocationID")}}


def web_config_matches(site, web):
    fields = json.loads(web.read_text())
    return (isinstance(fields, dict) and set(fields) <= {"nominal_memory_gib"}
            and load_site(web).nominal_memory_gib == load_site(site).nominal_memory_gib)


def audit(site, web, driver, kernel):
    try:
        expected = manifest(ROOT)
    except (ValueError, OSError, TypeError, RuntimeError):
        return {"distribution": False}, False
    result = {"distribution": True}
    try:
        result["site"] = web_config_matches(site, web)
    except (ValueError, OSError, TypeError):
        result["site"] = False
    ok = result["site"]
    for unit in UNITS:
        try:
            props = show(unit)
            item = inspect_unit(unit, props, expected)
            if unit == "r1-fan-curve.service":
                # systemd expands %v in EnvironmentFiles, so check the source too.
                source = Path(props["FragmentPath"]).read_text()
                files = [s.strip() for s in source.splitlines() if s.strip().startswith("EnvironmentFile=")]
                if (files != [f"EnvironmentFile={driver}"] or
                        props.get("EnvironmentFiles") != f"{str(driver).replace('%v', kernel)} (ignore_errors=no)"):
                    item["errors"].append("driver_binding")
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            item = {"errors": ["unverified"]}
        result[unit] = item
        if item["errors"]:
            ok = False
    return result, ok
