"""Internal cache operations for backend notifications and measurements."""

from flask import Blueprint, current_app, jsonify

cache_blueprint = Blueprint("cache", __name__, url_prefix="/cache")


@cache_blueprint.post("/invalidate/<int:book_id>")
def invalidate_book(book_id):
    print(f"[FRONTEND] Received invalidation for book {book_id}", flush=True)
    if book_id == 0:
        return invalid_book_id(book_id)

    try:
        current_app.extensions["book_cache"].invalidate(book_id)
    except Exception:
        current_app.logger.exception("Cache invalidation failed for book %s", book_id)
        return jsonify(error="Cache invalidation failed"), 500

    print(f"[FRONTEND] Invalidation acknowledged for book {book_id}", flush=True)
    return jsonify(status="invalidated", book_id=book_id)


@cache_blueprint.post("/invalidate/<book_id>")
def invalid_book_id(book_id):
    current_app.logger.warning("Invalid book ID for invalidation: %r", book_id)
    return jsonify(error="Book ID must be a positive integer"), 400


@cache_blueprint.get("/stats")
def cache_stats():
    return jsonify(current_app.extensions["book_cache"].stats())
