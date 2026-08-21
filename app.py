import os
import subprocess
import yaml
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader
from dotenv import load_dotenv
import docker

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

app = FastAPI()

CONFIG_PATH = BASE_DIR / "services.yaml"
DASHBOARD_KEY = os.environ.get("DASHBOARD_KEY", "")

jinja_env = Environment(
    loader=FileSystemLoader(str(BASE_DIR / "templates")),
    autoescape=True,
)

_docker_client = None


def get_docker():
    global _docker_client
    if _docker_client is None:
        try:
            _docker_client = docker.from_env()
        except Exception:
            pass
    return _docker_client


def require_auth(authorization: str = Header(None)):
    """Check Bearer token. Raises 401 if missing or wrong."""
    if not DASHBOARD_KEY:
        return  # No key configured = open
    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")
    # Accept "Bearer <key>" or raw key
    token = authorization.replace("Bearer ", "").strip()
    if token != DASHBOARD_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")


def load_config():
    txt = CONFIG_PATH.read_text()
    raw = yaml.safe_load(txt) or {}
    return raw.get("services", {})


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
                used = int(parts[0])
                total = int(parts[1])
                temp = int(parts[2])
                util = int(parts[3])
                gpus.append({
                    "used_mb": used,
                    "total_mb": total,
                    "used_gb": round(used / 1024, 1),
                    "total_gb": round(total / 1024, 1),
                    "pct": round(used / total * 100, 1) if total else 0,
                    "temp_c": temp,
                    "util_pct": util,
                })
        return gpus
    except Exception:
        return None


def get_container_status(name: str) -> dict:
    client = get_docker()
    if client is None:
        return {"state": "docker_unavailable", "running": False, "image": "-", "created": ""}
    try:
        c = client.containers.get(name)
        return {
            "state": c.status,
            "running": c.status == "running",
            "image": c.image.tags[0] if c.image.tags else c.image.short_id,
            "created": c.attrs.get("Created", ""),
        }
    except docker.errors.NotFound:
        return {"state": "not_found", "running": False, "image": "-", "created": ""}


@app.get("/", response_class=HTMLResponse)
def index():
    """Unauthenticated — serves the HTML shell with auth gate in JS."""
    tmpl = jinja_env.get_template("index.html")
    html = tmpl.render(has_key=bool(DASHBOARD_KEY))
    return HTMLResponse(content=html, status_code=200)


@app.get("/api/data")
def api_data(authorization: str = Header(None)):
    """Protected endpoint: returns JSON with GPU + container data."""
    require_auth(authorization)

    groups = load_config()
    gpus = get_gpu_info()
    docker_available = get_docker() is not None

    services = []
    for group_name, items in groups.items():
        group_services = []
        for s in items:
            name = s["name"]
            status = get_container_status(name)
            group_services.append({
                "label": s.get("label", name),
                "name": name,
                "icon": s.get("icon", "container"),
                "description": s.get("description", ""),
                "href": s.get("href", ""),
                "status": status,
            })
        services.append({"name": group_name, "services": group_services})

    return {
        "services": services,
        "gpus": gpus,
        "docker_available": docker_available,
    }


@app.post("/api/container/{name}/action")
def container_action(name: str, action: str, authorization: str = Header(None)):
    """Protected: start/stop/restart a container."""
    require_auth(authorization)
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
    """Verify the key without exposing it in server logs."""
    body = await request.body()
    key = body.decode().strip().strip('"')
    if not DASHBOARD_KEY or key == DASHBOARD_KEY:
        return {"ok": True}
    return JSONResponse(status_code=401, content={"ok": False, "error": "Invalid key"})
