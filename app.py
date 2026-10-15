import json
import glob
import os
import socket
import subprocess
import struct
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader
from dotenv import load_dotenv
import docker

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

app = FastAPI()

DASHBOARD_KEY = os.environ.get("DASHBOARD_KEY", "")
ALLOWED_CONTAINERS = set(os.environ.get("ALLOWED_CONTAINERS", "").split(","))

jinja_env = Environment(
    loader=FileSystemLoader(str(BASE_DIR / "templates")),
    autoescape=True,
)

_docker_client = None

META_FILE = BASE_DIR / "meta.json"


def get_docker():
    global _docker_client
    if _docker_client is None:
        try:
            _docker_client = docker.from_env()
        except Exception:
            pass
    return _docker_client


def require_auth(authorization: str = Header(None)):
    if not DASHBOARD_KEY:
        return
    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.replace("Bearer ", "").strip()
    if token != DASHBOARD_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")


def get_gpu_info():
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,temperature.gpu,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10
        )
        if r.returncode != 0:
            return None
        gpus = []
        for line in r.stdout.strip().split("\n"):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) == 4:
                used, total, temp, util = [int(x) for x in parts]
                gpus.append({
                    "used_gb": round(used / 1024, 1),
                    "total_gb": round(total / 1024, 1),
                    "pct": round(used / total * 100, 1) if total else 0,
                    "temp_c": temp,
                    "util_pct": util,
                })
        return gpus
    except Exception:
        return None
# ---- System metrics (CPU / RAM / power) ----

_last_cpu = None


def _read_cpu_times():
    """(overall (total, idle), per-core [(total, idle)]) from /proc/stat."""
    try:
        with open("/proc/stat") as f:
            lines = f.readlines()
    except Exception:
        return None, None
    total = None
    cores = []
    for line in lines:
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        vals = [int(v) for v in parts[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
        t = sum(vals)
        if parts[0] == "cpu":
            total = (t, idle)
        else:
            cores.append((t, idle))
    return total, cores


def get_cpu_stats():
    """Overall + per-core CPU % over the gap since the previous call."""
    global _last_cpu
    total, cores = _read_cpu_times()
    if total is None:
        return None
    if _last_cpu is None:
        _last_cpu = (total, cores)
        return None
    pt, pc = _last_cpu
    _last_cpu = (total, cores)
    dtotal = total[0] - pt[0]
    didle = total[1] - pt[1]
    overall = 100.0 * (dtotal - didle) / dtotal if dtotal else 0.0
    out = []
    for i in range(len(cores)):
        if i < len(pc):
            dt = cores[i][0] - pc[i][0]
            di = cores[i][1] - pc[i][1]
            out.append(100.0 * (dt - di) / dt if dt else 0.0)
        else:
            out.append(0.0)
    return {"pct": round(overall, 1), "cores": [round(c, 1) for c in out]}


def get_ram_stats():
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, rest = line.partition(":")
                fields = rest.split()
                if fields:
                    info[k.strip()] = int(fields[0])  # kB
    except Exception:
        return None
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = total - avail
    pct = 100.0 * used / total if total else 0.0
    return {
        "total_gb": round(total / 1048576, 1),
        "used_gb": round(used / 1048576, 1),
        "pct": round(pct, 1),
    }


def get_temp_stats():
    """CPU temperature from sysfs when the kernel exposes it. WSL2's kernel
    has no hwmon/thermal zones, so this returns None there."""
    temps = []
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        zone = Path(path).parent
        try:
            ztype = zone.joinpath("type").read_text().strip().lower()
        except Exception:
            ztype = ""
        if not any(k in ztype for k in ("cpu", "x86_pkg", "core", "k10")):
            continue
        try:
            temps.append(int(Path(path).read_text().strip()) / 1000.0)
        except Exception:
            pass
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            name = Path(d, "name").read_text().strip().lower()
        except Exception:
            continue
        if not any(k in name for k in ("k10temp", "coretemp", "x86_pkg_temp", "cpu")):
            continue
        for f in Path(d).glob("temp*_input"):
            try:
                temps.append(int(f.read_text().strip()) / 1000.0)
            except Exception:
                pass
    if not temps:
        return None
    return {"celsius": round(max(temps), 1)}


def _parse_num(raw, suffix):
    if raw is None:
        return None
    try:
        return float(str(raw).replace(suffix, "").strip())
    except ValueError:
        return None


def _parse_nut_records(buf):
    """NUT protocol (same UPS feed GaugeCluster2 reads): 2-byte network-order
    length, then 'key:value' record; a length-0 record terminates."""
    out = {}
    i, n = 0, len(buf)
    done = False
    while i + 2 <= n:
        length = int.from_bytes(buf[i:i + 2], "big")
        i += 2
        if length == 0:
            done = True
            break
        if i + length > n:
            break
        rec = buf[i:i + length].decode("ascii", "replace")
        i += length
        if ":" in rec:
            k, _, v = rec.partition(":")
            out[k.strip()] = v.strip()
    return out, done


def get_power_info():
    """Mains wattage from the UPS status server (same NUT tap as GaugeCluster2)."""
    host = os.environ.get("UPS_HOST", "host.docker.internal")
    port = int(os.environ.get("UPS_PORT", "3551"))
    data = {}
    try:
        with socket.create_connection((host, port), timeout=2) as s:
            cmd = b"status"
            s.sendall(struct.pack(">H", len(cmd)) + cmd)
            buf = b""
            while True:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
                data, done = _parse_nut_records(buf)
                if done:
                    break
    except Exception:
        return None
    if not data:
        return None
    nominal = _parse_num(data.get("NOMPOWER"), "Watts")
    pct = _parse_num(data.get("LOADPCT"), "Percent")
    watts = (pct / 100.0 * nominal) if (pct is not None and nominal is not None) else None
    return {"watts": round(watts) if watts is not None else None}


_pt0, _pc0 = _read_cpu_times()
if _pt0 is not None:
    _last_cpu = (_pt0, _pc0)


def image_label(c) -> str:
    try:
        img = c.image
        return (img.tags or [img.short_id])[0]
    except Exception:
        # Image deleted after the container was created; show the
        # creation-time reference instead of failing the whole payload.
        return c.attrs.get("Config", {}).get("Image", "") or c.short_id


def list_containers():
    client = get_docker()
    if client is None:
        return {"running": [], "stopped": []}, False

    try:
        all_containers = client.containers.list(all=True)
    except Exception:
        return {"running": [], "stopped": []}, True

    running = []
    stopped = []

    for c in all_containers:
        cid = c.short_id
        info = {
            "name": c.name,
            "id": cid,
            "state": c.status,
            "image": image_label(c),
            "created": c.attrs.get("Created", ""),
            "ports": [],
        }
        for p in (c.ports or []):
            if isinstance(p, dict):
                host_port = p.get("HostPort", "")
                container_port = p.get("ContainerPort", "")
                if host_port:
                    info["ports"].append(f"{host_port}:{container_port}")
            elif isinstance(p, str):
                info["ports"].append(p)

        # Allowlist check: match by name or short_id
        allowed = bool(ALLOWED_CONTAINERS) and (c.name in ALLOWED_CONTAINERS or cid in ALLOWED_CONTAINERS)
        info["allowed"] = allowed

        if c.status == "running":
            running.append(info)
        else:
            stopped.append(info)

    return {"running": running, "stopped": stopped}, True


def load_meta():
    if META_FILE.exists():
        try:
            return json.loads(META_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_meta(data: dict):
    META_FILE.write_text(json.dumps(data, indent=2))


@app.get("/", response_class=HTMLResponse)
def index():
    tmpl = jinja_env.get_template("index.html")
    html = tmpl.render(has_key=bool(DASHBOARD_KEY))
    return HTMLResponse(content=html, status_code=200)


@app.get("/api/data")
def api_data(authorization: str = Header(None)):
    require_auth(authorization)
    gpus = get_gpu_info()
    containers, docker_available = list_containers()
    allowed_order = [x for x in os.environ.get("ALLOWED_CONTAINERS", "").split(",") if x]
    return {
        "gpus": gpus,
        "containers": containers,
        "system": {
            "cpu": get_cpu_stats(),
            "temp": get_temp_stats(),
            "ram": get_ram_stats(),
            "power": get_power_info(),
        },
        "allowed_order": allowed_order,
        "docker_available": docker_available,
        "meta": load_meta(),
    }


@app.put("/api/meta")
async def api_meta_update(request: Request, authorization: str = Header(None)):
    require_auth(authorization)
    body = json.loads(await request.body())
    save_meta(body)
    return {"ok": True}


@app.post("/api/container/{name}/action")
def container_action(name: str, action: str, authorization: str = Header(None)):
    require_auth(authorization)

    # Check allowlist
    if ALLOWED_CONTAINERS and name not in ALLOWED_CONTAINERS:
        client = get_docker()
        if client:
            try:
                c = client.containers.get(name)
                if c.short_id not in ALLOWED_CONTAINERS:
                    return {"ok": False, "error": "Container not in allowlist"}
            except Exception:
                return {"ok": False, "error": "Container not found or not in allowlist"}
        else:
            return {"ok": False, "error": "Container not in allowlist"}

    client = get_docker()
    if client is None:
        return {"ok": False, "error": "Docker daemon not available"}
    try:
        c = client.containers.get(name)
        if action == "start":
            c.start()
        elif action == "stop":
            c.stop(timeout=30)
        elif action == "restart":
            c.restart()
        return {"ok": True, "state": c.status}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/auth")
async def check_key(request: Request):
    body = await request.body()
    key = body.decode().strip().strip('"')
    if not DASHBOARD_KEY or key == DASHBOARD_KEY:
        return {"ok": True}
    return JSONResponse(status_code=401, content={"ok": False, "error": "Invalid key"})
