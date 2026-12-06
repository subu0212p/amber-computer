"""Live dashboard: read-only view of a run plus approve/reject and advance controls.
The dashboard never executes actions itself; it records decisions and the agent process acts."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from ..engine import record_decision
from ..store import Store
from ..views import snapshot_readonly

HERE = Path(__file__).parent


class Decision(BaseModel):
    key: str
    decision: str
    by: str = "pm@helios-gc.example"
    note: str = ""


def make_app(run: Path) -> FastAPI:
    run = Path(run)
    app = FastAPI(title="Amber Computer")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (HERE / "index.html").read_text()

    @app.get("/api/state")
    def state():
        if not (run / "state.db").exists():
            return JSONResponse({"empty": True})
        return JSONResponse(snapshot_readonly(run))

    @app.post("/api/decide")
    def decide(d: Decision):
        return {"result": record_decision(Store(run / "state.db"), d.key, d.decision, d.by, d.note)}

    @app.post("/api/advance")
    def advance(n: int = 1):
        st = Store(run / "state.db")
        st.begin()
        st.set("advance_budget", st.get("advance_budget", 0) + n)
        st.commit()
        return {"ok": True}

    return app
