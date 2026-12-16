
import requests

from flask import Blueprint, current_app, jsonify

if __package__:
    from .cache import BookCache
    from .load_balancer import RoundRobin
else:
    # Lab 1 also loads this file directly with importlib.
    import sys
    from pathlib import Path

    frontend_dir = str(Path(__file__).resolve().parent)
    if frontend_dir not in sys.path:
        sys.path.append(frontend_dir)
    from cache import BookCache
    from load_balancer import RoundRobin

# Routes related to book search and information.
catalog_blueprint = Blueprint("catalog", __name__)


@catalog_blueprint.record_once
def init_catalog(state):
    state.app.extensions["book_cache"] = BookCache()
    state.app.extensions["catalog_pool"] = RoundRobin.from_env(
        "CATALOG", "http://localhost:5001"
    )


def forward_catalog_request(endpoint):
    """Forward a GET request to the Catalog Service."""
    replica = current_app.extensions["catalog_pool"].select()
    print(f"[FRONTEND] Catalog replica: {replica} endpoint: {endpoint}", flush=True)
    try:
        response = requests.get(
            f"{replica}{endpoint}",
            timeout=5
        )

        # Forward the JSON response and HTTP status.
        return jsonify(response.json()), response.status_code

    except requests.Timeout:
        print("[FRONTEND] Catalog request timed out", flush=True)
        return jsonify({
            "error": "Catalog service timeout"
        }), 504

    except (requests.RequestException, ValueError):
        print("[FRONTEND] Catalog service unavailable", flush=True)
        return jsonify({
            "error": "Catalog service unavailable"
        }), 503


@catalog_blueprint.route("/search/<topic>", methods=["GET"])
def search_books(topic):
    print(f"[FRONTEND] Searching for topic: {topic}", flush=True)

    # Requests handles URL encoding for the topic.
    from urllib.parse import quote
    return forward_catalog_request(
        f"/search/{quote(topic, safe='')}"
    )


@catalog_blueprint.route("/info/<int:item_id>", methods=["GET"])
def book_info(item_id):
    print(f"[FRONTEND] Requesting book info: {item_id}", flush=True)

    cache = current_app.extensions["book_cache"]
    data, generation = cache.lookup(item_id)
    if data is not None:
        return current_app.response_class(data, mimetype="application/json")

    response, status = forward_catalog_request(f"/info/{item_id}")
    if status == 200:
        cache.store(item_id, response.get_data(), generation)
    return response, status
