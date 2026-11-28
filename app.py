from __future__ import annotations
import json
import os
import threading
import time
from pathlib import Path
from typing import Any
import paramiko
from flask import Flask, jsonify, render_template

app = Flask(__name__)

SSH_HOST = os.environ.get("SSH_HOST", "10.0.0.10")
SSH_PORT = int(os.environ.get("SSH_PORT", "22"))
SSH_USER = os.environ.get("SSH_USER", "truenas_admin")
SSH_KEY = os.environ.get("SSH_KEY", "/run/secrets/dashboard_key")

# Optional Mac whose CPU/GPU, temperatures and storage I/O are shown too.
# Leave MAC_SSH_HOST unset to hide the Mac card.
MAC_SSH_HOST = os.environ.get("MAC_SSH_HOST", "")
MAC_SSH_PORT = int(os.environ.get("MAC_SSH_PORT", "22"))
MAC_SSH_USER = os.environ.get("MAC_SSH_USER", "")
MAC_SSH_KEY = os.environ.get("MAC_SSH_KEY", SSH_KEY)

# (host, port, user, key path)
SshTarget = tuple[str, int, str, str]
TRUENAS: SshTarget = (SSH_HOST, SSH_PORT, SSH_USER, SSH_KEY)
MAC: SshTarget = (MAC_SSH_HOST, MAC_SSH_PORT, MAC_SSH_USER, MAC_SSH_KEY)


# One shared connection per host: opening a new SSH client per command (4 per
# poll) churns transport threads and crypto state, which steadily grows memory.
_ssh_clients: dict[SshTarget, paramiko.SSHClient] = {}
_ssh_lock = threading.Lock()


def get_ssh_client(target: SshTarget = TRUENAS) -> paramiko.SSHClient:
    host, port, user, key = target

    with _ssh_lock:
        existing = _ssh_clients.pop(target, None)
        if existing is not None:
            transport = existing.get_transport()
            if transport is not None and transport.is_active():
                _ssh_clients[target] = existing
                return existing
            existing.close()

        key_path = Path(key)
        if not key_path.is_file():
            raise RuntimeError(
                f"SSH private key is missing or is not a file: {key}. "
                "Restore the private key and check the container secret/bind mount."
            )
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        try:
            client.connect(
                hostname=host,
                port=port,
                username=user,
                key_filename=key,
                timeout=5,
                banner_timeout=5,
                auth_timeout=5,
            )
        except Exception:
            client.close()
            raise

        client.get_transport().set_keepalive(30)
        _ssh_clients[target] = client
        return client


def reset_ssh_client(target: SshTarget, client: paramiko.SSHClient) -> None:
    with _ssh_lock:
        if _ssh_clients.get(target) is client:
            del _ssh_clients[target]
    client.close()


def ssh_command(
    command: str,
    timeout: int = 15,
    target: SshTarget = TRUENAS,
) -> str:
    client = get_ssh_client(target)

    try:
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
    except (paramiko.SSHException, EOFError, OSError):
        # Connection went stale; the next call reconnects.
        reset_ssh_client(target, client)
        raise

    try:
        output = stdout.read().decode(
            "utf-8",
            errors="replace"
        ).strip()

        error = stderr.read().decode(
            "utf-8",
            errors="replace"
        ).strip()

        exit_code = stdout.channel.recv_exit_status()

        if exit_code != 0:
            raise RuntimeError(
                f"Command failed ({exit_code}): "
                f"{command}\n{error}"
            )

        return output

    finally:
        stdout.channel.close()


def parse_cpu() -> dict[str, Any]:
    command = r"""
python3 - <<'PYCPU'
import glob
import json
import os
import re

with open('/proc/cpuinfo', encoding='utf-8') as f:
    text = f.read()

clocks = [
    float(value)
    for value in re.findall(
        r'^cpu MHz\s*:\s*([\d.]+)',
        text,
        re.MULTILINE
    )
]

with open('/proc/loadavg', encoding='utf-8') as f:
    load = [float(x) for x in f.read().split()[:3]]

with open('/proc/stat', encoding='utf-8') as f:
    first = f.readline().split()[1:]

values = list(map(int, first))

idle = values[3] + values[4]
total = sum(values)

cpu_temp_c = None

for hwmon in glob.glob('/sys/class/hwmon/hwmon*'):
    try:
        with open(
            os.path.join(hwmon, 'name'),
            encoding='utf-8'
        ) as f:
            sensor_name = f.read().strip()
    except OSError:
        continue

    if sensor_name != 'k10temp':
        continue

    candidates = []

    for input_path in glob.glob(
        os.path.join(hwmon, 'temp*_input')
    ):
        base = input_path[:-6]
        label_path = base + '_label'

        try:
            with open(
                input_path,
                encoding='utf-8'
            ) as f:
                value = (
                    float(f.read().strip()) / 1000.0
                )
        except (OSError, ValueError):
            continue

        label = ''

        try:
            with open(
                label_path,
                encoding='utf-8'
            ) as f:
                label = f.read().strip()
        except OSError:
            pass

        priority = 2

        if label == 'Tctl':
            priority = 0
        elif label == 'Tdie':
            priority = 1

        candidates.append(
            (priority, value)
        )

    if candidates:
        candidates.sort(
            key=lambda item: item[0]
        )
        cpu_temp_c = candidates[0][1]
        break


fan_data = {
    'cpu_fan_rpm': None,
    'cpu_fan_pwm': None,
    'case_fans': {}
}

for hwmon in glob.glob('/sys/class/hwmon/hwmon*'):
    try:
        with open(
            os.path.join(hwmon, 'name'),
            encoding='utf-8'
        ) as f:
            sensor_name = f.read().strip()
    except OSError:
        continue

    if sensor_name not in ('nct6683', 'nct6687'):
        continue

    def read_int(filename):
        path = os.path.join(hwmon, filename)

        try:
            with open(
                path,
                encoding='utf-8'
            ) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    cpu_rpm = read_int('fan1_input')
    cpu_pwm_raw = read_int('pwm1')

    fan_data['cpu_fan_rpm'] = cpu_rpm

    if cpu_pwm_raw is not None:
        fan_data['cpu_fan_pwm'] = (
            cpu_pwm_raw / 255.0 * 100.0
        )

    case_mapping = {
        'Case Fan 1': 'fan3_input',
        'Case Fan 2': 'fan5_input',
        'Case Fan 3': 'fan8_input',
    }

    for label, filename in case_mapping.items():
        rpm = read_int(filename)

        if rpm is not None:
            fan_data['case_fans'][label] = rpm

    break

# Memory information
mem_info = {}
try:
    with open('/proc/meminfo', encoding='utf-8') as f:
        for line in f:
            if line.startswith('MemTotal:'):
                mem_info['total'] = int(line.split()[1]) * 1024
            elif line.startswith('MemAvailable:'):
                mem_info['available'] = int(line.split()[1]) * 1024
except (OSError, ValueError):
    pass

memory_used_bytes = None
memory_used_percent = None
memory_arc_bytes = None
if 'total' in mem_info and 'available' in mem_info:
    # Read ZFS ARC size from /proc/spl/kstat/zfs/arcstats
    try:
        with open('/proc/spl/kstat/zfs/arcstats', encoding='utf-8') as f:
            for line in f:
                if line.startswith('size'):
                    arc_size = int(line.split()[2])  # Third column is the size in bytes
                    memory_arc_bytes = arc_size
                    break
    except (OSError, ValueError):
        memory_arc_bytes = 0  # If file is missing or unreadable, treat ARC as 0

    # Calculate used memory, subtracting ZFS ARC from available to avoid overcounting
    raw_used = mem_info['total'] - mem_info['available']
    adjusted_used = max(0, raw_used - (memory_arc_bytes or 0))
    memory_used_bytes = adjusted_used
    memory_used_percent = (memory_used_bytes / mem_info['total']) * 100 if mem_info['total'] > 0 else 0

print(json.dumps({
    'clock_avg_mhz':
        sum(clocks) / len(clocks)
        if clocks else 0,

    'clock_max_mhz':
        max(clocks)
        if clocks else 0,

    'clocks_mhz': clocks,

    'temperature_c': cpu_temp_c,

    'logical_cpus': os.cpu_count(),

    'load_1': load[0],
    'load_5': load[1],
    'load_15': load[2],

    'cpu_total_ticks': total,
    'cpu_idle_ticks': idle,

    'cpu_fan_rpm':
        fan_data['cpu_fan_rpm'],

    'cpu_fan_pwm':
        fan_data['cpu_fan_pwm'],

    'case_fans':
        fan_data['case_fans'],

    'memory_used_bytes': memory_used_bytes,
    'memory_total_bytes': mem_info.get('total'),
    'memory_used_percent': memory_used_percent,
    'memory_arc_bytes': memory_arc_bytes,
}))
PYCPU
"""

    return json.loads(
        ssh_command(command)
    )


def parse_gpu() -> dict[str, Any]:
    query = (
        "utilization.gpu,"
        "utilization.memory,"
        "clocks.current.graphics,"
        "clocks.current.memory,"
        "memory.used,"
        "memory.total,"
        "temperature.gpu,"
        "power.draw,"
        "utilization.encoder,"
        "utilization.decoder,"
        "fan.speed"
    )

    command = (
        f"nvidia-smi --query-gpu={query} "
        "--format=csv,noheader,nounits | head -1"
    )

    fields = [
        field.strip()
        for field in ssh_command(command).split(",")
    ]

    if len(fields) != 11:
        raise RuntimeError(
            f"Unexpected nvidia-smi output: {fields}"
        )

    def number(value: str) -> float:
        try:
            return float(value)
        except ValueError:
            return 0.0

    return {
        "gpu_util":
            number(fields[0]),

        "memory_controller_util":
            number(fields[1]),

        "core_clock_mhz":
            number(fields[2]),

        "memory_clock_mhz":
            number(fields[3]),

        "vram_used_mib":
            number(fields[4]),

        "vram_total_mib":
            number(fields[5]),

        "temperature_c":
            number(fields[6]),

        "power_w":
            number(fields[7]),

        "encoder_util":
            number(fields[8]),

        "decoder_util":
            number(fields[9]),

        "fan_percent":
            number(fields[10]),
    }


def parse_gpu_process_lines(output: str) -> list[dict[str, Any]]:
    processes = []

    for line in output.splitlines():
        # The name may itself contain commas, so split off pid and memory.
        pid, _, rest = line.partition(",")
        name, _, memory = rest.rpartition(",")

        try:
            pid_number = int(pid.strip())
        except ValueError:
            continue

        try:
            memory_mib: float | None = float(memory.strip())
        except ValueError:
            # "[N/A]" / "[Not Supported]" on some drivers.
            memory_mib = None

        processes.append({
            "pid": pid_number,
            "process_name": name.strip() or "<unknown>",
            "used_memory_mib": memory_mib,
        })

    return processes


def parse_gpu_processes() -> dict[str, Any]:
    output = ssh_command(
        "nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory "
        "--format=csv,noheader,nounits"
    )

    processes = parse_gpu_process_lines(output)

    return {
        "processes": processes,
        "count": len(processes),
    }


def parse_disk_temperatures() -> dict[str, Any]:
    source = Path(__file__).with_name("disk_probe.py").read_text()
    return json.loads(ssh_command("python3 - <<'PYDISKS'\n" + source + "\nPYDISKS", timeout=90))


def parse_mac() -> dict[str, Any]:
    # Use the system Python: Homebrew's is not on PATH for non-login SSH.
    source = Path(__file__).with_name("mac_probe.py").read_text()
    return json.loads(ssh_command(
        "/usr/bin/python3 -I - <<'PYMAC'\n" + source + "\nPYMAC",
        timeout=30,
        target=MAC,
    ))


def parse_pool_io() -> dict[str, Any]:
    output = ssh_command(
        "zpool iostat -Hp 1 2",
        timeout=20,
    )

    pools: dict[
        str,
        dict[str, float]
    ] = {}

    for line in output.splitlines():
        fields = line.split()

        if len(fields) < 7:
            continue

        pool_name = fields[0]

        try:
            read_bps = float(fields[5])
            write_bps = float(fields[6])
        except ValueError:
            continue

        pools[pool_name] = {
            "read_bps": read_bps,
            "write_bps": write_bps,
        }

    return {
        "pools": pools,
        "count": len(pools),
    }


@app.get("/")
def index():
    return render_template(
        "index.html"
    )


@app.get("/api/metrics")
def metrics():
    result: dict[str, Any] = {
        "timestamp": time.time(),
        "errors": [],
    }

    collectors = {
        "cpu":
            parse_cpu,

        "gpu":
            parse_gpu,

        "gpu_processes":
            parse_gpu_processes,

        "disks":
            parse_disk_temperatures,

        "pools":
            parse_pool_io,
    }

    if MAC_SSH_HOST:
        collectors["mac"] = parse_mac

    for name, collector in collectors.items():
        try:
            result[name] = collector()
        except Exception as exc:
            result[name] = None
            result["errors"].append(
                f"{name}: {exc}"
            )

    return jsonify(result)


@app.get("/health")
def health():
    return jsonify({
        "status": "ok"
    })


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=8080,
        debug=False
    )
