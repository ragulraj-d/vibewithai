"""Run with: flask --app app run (install flask first)."""

from flask import Flask, Response, jsonify

app = Flask(__name__)


@app.get("/health")
def health() -> Response:
    """Expose a minimal health endpoint."""
    return jsonify(status="ok")
