"""FastAPI backend for the Raichur Municipal Corporation Property-Tax Dashboard.

Deployment build — serves only the login + 3D dashboard pages and the single
endpoint the dashboard fetches its data from. The SlumMap NLP/POC, Neon DB
flow, and all related services have been removed.
"""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from services.property_tax_dashboard import load_dashboard

load_dotenv(BACKEND_DIR / ".env")

app = FastAPI(title="Raichur Municipal Corporation Dashboard")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_DIR = PROJECT_ROOT / "frontend"
COLLECTOR_DIR = FRONTEND_DIR / "property tax collector"


@app.get("/")
async def root():
    # Land on the Property-Tax Collector login; login.html forwards to /dashboard
    # once a session is set.
    return RedirectResponse(url="/login", status_code=302)


@app.get("/login")
async def collector_login_page():
    page = COLLECTOR_DIR / "login.html"
    if not page.exists():
        return JSONResponse({"error": "login.html not found"}, status_code=500)
    return FileResponse(str(page))


@app.get("/dashboard")
async def property_tax_dashboard_page():
    page = COLLECTOR_DIR / "dashboard.html"
    if not page.exists():
        return JSONResponse({"error": "dashboard.html not found"}, status_code=500)
    return FileResponse(str(page))


@app.get("/api/dashboard/properties")
async def dashboard_properties(kmz: str = "dayanada"):
    """Building footprints + synthetic property-tax records for the dashboard.

    The dashboard pre-loads the bundled Dayananda KMZ silently; the result is
    cached server-side, so the first call parses the KMZ and later calls are
    instant.
    """
    try:
        return load_dashboard(kmz)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Dashboard load failed: {exc}") from exc


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
