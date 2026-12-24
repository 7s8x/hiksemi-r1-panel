"""Read-only preflight. Never loads a module or writes to hardware."""
import argparse
import ctypes.util
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess




def check_module(module, expected_sha, *, kernel=None):
    """Validate only a user-supplied module; never insert it."""
    if not module or not expected_sha or len(expected_sha) != 64:
        return False
    try:
        if not Path(module).is_absolute():
            return False
        if hashlib.sha256(Path(module).read_bytes()).hexdigest() != expected_sha:
            return False
        release = kernel or os.uname().release
        result = subprocess.run(["modinfo", "-F", "vermagic", module], capture_output=True,
                                text=True, check=True, timeout=3)
        return result.stdout.split()[0] == release
    except (OSError, subprocess.SubprocessError, IndexError, UnicodeError):
        return False


DRIVERS = Path("/var/lib/r1-panel/drivers")


def check_driver_file(kernel, directory=DRIVERS, legacy=None):
    """Read the documented two-assignment subset, never source an env file."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", kernel):
        return False
    source = legacy or directory / (kernel + ".env")
    values = {}
    try:
        for line in source.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith(("#", ";")):
                continue
            key, sep, value = line.partition("=")
            if not sep or key in values or key not in ("R1_IT87_MODULE", "R1_IT87_SHA256"):
                return False
            if not re.fullmatch(r"[A-Za-z0-9_./+-]+", value):
                return False
            values[key] = value
    except (OSError, UnicodeError):
        return False
    return check_module(values.get("R1_IT87_MODULE"), values.get("R1_IT87_SHA256"), kernel=kernel)


def report():
    from r1_site_config import SITE, bay_states, discover_bays
    results = {}
    try:
        results["board"] = Path("/sys/class/dmi/id/board_name").read_text().strip() == "HS-AFS-R1"
    except OSError:
        results["board"] = False
    results["framebuffer"] = Path("/dev/fb0").exists()
    results["backlight"] = Path("/sys/class/backlight/intel_backlight/max_brightness").exists()
    try:
        text = Path("/proc/bus/input/devices").read_text()
        results["touch"] = "CST0836:00 0911:5288" in text
    except OSError:
        results["touch"] = False
    for command in ("pvesh", "pvesm", "qm", "chvt", "modinfo"):
        results["command_" + command] = shutil.which(command) is not None
    results["cairo"] = ctypes.util.find_library("cairo") is not None
    results["fontconfig"] = ctypes.util.find_library("fontconfig") is not None
    results["font"] = Path(__file__).with_name("assets").joinpath("fonts/NotoSansSC-VF.ttf").is_file()
    results["bay_states"] = list(bay_states(discover_bays()))
    results["bay_configuration"] = not any(s in ("missing", "unexpected") for s in results["bay_states"])
    from r1_fan_curve import named_hwmon, temperatures
    results["fan_sensor"] = len(named_hwmon("it8613")) == 1
    cpu, drive, count = temperatures()
    results["temperature_sources"] = cpu is not None and count == len(SITE.occupied_bays) and (count == 0 or drive is not None)
    results["configured_driver"] = check_module(os.environ.get("R1_IT87_MODULE"),
                                                os.environ.get("R1_IT87_SHA256"))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-driver", action="store_true")
    parser.add_argument("--kernel", action="append", help="exact release to verify, repeatable")
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--driver-dir", type=Path)
    paths.add_argument("--driver-file", type=Path, help="explicit legacy driver.env")
    parser.add_argument("--check-deployment", action="store_true")
    parser.add_argument("--site", type=Path)
    parser.add_argument("--web-site", type=Path)
    args = parser.parse_args()
    if args.check_deployment:
        if args.check_driver:
            parser.error("select only one check")
        current = os.uname().release
        directory = args.driver_dir or DRIVERS
        try:
            from r1_deployment import audit
            data, ok = audit(args.site or os.environ.get("R1_SITE_CONFIG", "/var/lib/r1-panel/site.json"),
                             args.web_site or Path("/etc/r1-panel/web-site.json"),
                             args.driver_file or directory / "%v.env", current)
        except (ValueError, OSError):
            data, ok = {"configuration": False}, False
        data["drivers"] = {k: check_driver_file(k, directory, args.driver_file)
                           for k in [current, *(args.kernel or [])]}
        print(json.dumps(data, indent=2))
        return 0 if ok and all(data["drivers"].values()) else 1
    if args.site or args.web_site:
        parser.error("site overrides require --check-deployment")
    if args.kernel or args.driver_dir or args.driver_file:
        if args.check_driver:
            parser.error("--check-driver verifies the running kernel from the service environment only")
        checks = {k: check_driver_file(k, args.driver_dir or DRIVERS, args.driver_file)
                  for k in args.kernel or [os.uname().release]}
        print(json.dumps(checks, indent=2))
        return 0 if all(checks.values()) else 1
    if args.check_driver:
        return 0 if check_module(os.environ.get("R1_IT87_MODULE"), os.environ.get("R1_IT87_SHA256")) else 1
    data = report()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if all(value is True for key, value in data.items() if key != "bay_states") else 1


if __name__ == "__main__":
    raise SystemExit(main())
