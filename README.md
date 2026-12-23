# mattgpt

A FastAPI front for a fleet of self-hosted llama.cpp model servers.

`app.py` reads `meta.json` (the model registry: name, params, context, throughput, URL) and `services.yaml`, serves a web UI from `templates/`, and proxies chat requests to the registered backends over Docker. Each backend is its own container (see the `llama.cpp.docker.*` projects) reached through the WireGuard mesh.

## Layout

| Path | Purpose |
|------|---------|
| `app.py` | FastAPI app: UI, model registry, proxying |
| `meta.json` | Model registry (locked models, URLs, specs) |
| `services.yaml` | Service definitions |
| `templates/` | Jinja2 UI templates |
| `Dockerfile` / `docker-compose.yml` | Container build and deployment |

## License

MIT — see [LICENSE](LICENSE).