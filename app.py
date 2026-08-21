import json
import os
import subprocess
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
            "image": (c.image.tags or [c.image.short_id])[0],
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
