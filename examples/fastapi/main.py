"""Run with: uvicorn main:app --reload (install fastapi and uvicorn first)."""

from fastapi import FastAPI

app = FastAPI(title="vibewithai FastAPI example")


@app.get("/health")
def health() -> dict[str, str]:
    """Expose a minimal health endpoint."""
    return {"status": "ok"}
