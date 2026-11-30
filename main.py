from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from .db import SessionLocal
from .migrate import init_db
from .routers import admin, auth, herd, imports
from .seed import seed_all


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with SessionLocal() as db:
        seed_all(db)
    yield


app = FastAPI(title="HerdOS API", version="0.5.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(imports.router)
app.include_router(herd.router)


@app.get("/api/health", tags=["system"])
def health():
    return {"status": "ok"}


STATIC = Path(__file__).parent / "static"


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")
