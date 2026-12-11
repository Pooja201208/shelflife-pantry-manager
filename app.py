"""
ShelfLife - Smart Kitchen Pantry Manager
Flask backend serving pages, REST JSON APIs, PostgreSQL/SQLite persistence,
recipe customization, serving scaling, and TheMealDB discovery integration.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from flask import Flask, Response, jsonify, render_template, request

import database

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["ENV"] = os.environ.get("FLASK_ENV", "development")

# Initialize database & optionally seed sample data on startup
SEED_ON_START = os.environ.get("SEED_SAMPLE_DATA", "true").strip().lower() in ("1", "true", "yes")
database.init_db(seed=SEED_ON_START)

# Simple in-memory cache for TheMealDB responses to respect rate limits (10 min TTL)
_API_CACHE: Dict[str, Tuple[float, Any]] = {}
CACHE_TTL_SECONDS = 600
THEMEALDB_BASE = os.environ.get("THEMEALDB_BASE_URL", "https://www.themealdb.com/api/json/v1/1")

PREP_WORDS = {
    "fresh", "baby", "whole", "free-range", "organic", "roma", "cherry",
    "yellow", "red", "green", "white", "ground", "dried", "extra", "virgin",
    "boneless", "skinless", "large", "medium", "small", "raw", "frozen", "mature",
}

COMPOUND_DIFFERENTIATORS = {
    "juice", "sauce", "oil", "vinegar", "paste", "stock", "broth",
    "jam", "syrup", "wine", "powder", "butter", "milk", "cream", "bell",
}


def _cache_get(key: str) -> Optional[Any]:
    entry = _API_CACHE.get(key)
    if not entry:
        return None
    ts, payload = entry
    if time.time() - ts > CACHE_TTL_SECONDS:
        _API_CACHE.pop(key, None)
        return None
    return payload


def _cache_set(key: str, payload: Any) -> None:
    if len(_API_CACHE) > 200:
        _API_CACHE.clear()
    _API_CACHE[key] = (time.time(), payload)


def _fetch_json(url: str, timeout: int = 8) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Fetch JSON safely using urllib.request with timeout and error handling."""
    cached = _cache_get(url)
    if cached is not None:
        return cached, None

    req = Request(
        url,
        headers={"User-Agent": "ShelfLife-PantryManager/1.1"},
    )
    try:
        with urlopen(req, timeout=timeout) as response:
            if response.status != 200:
                return None, f"Recipe service returned status {response.status}."
            data = json.load(response)
            if isinstance(data, dict):
                _cache_set(url, data)
                return data, None
            return None, "Unexpected response format from recipe service."
    except HTTPError as err:
        if err.code == 429:
            return None, "Recipe service is temporarily busy (rate limit). Please wait a moment and try again."
        return None, f"Recipe service error (HTTP {err.code})."
    except (URLError, TimeoutError, OSError):
        return None, "Could not reach TheMealDB right now. Please check your internet connection and try again."
    except json.JSONDecodeError:
        return None, "Received unreadable data from the recipe service."


def search_online(ingredient: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Ask TheMealDB for meals that use one ingredient (or fall back to meal name search).
    """
    cleaned = ingredient.strip()
    if not cleaned:
        return [], None

    candidates = [cleaned]
    words = [w for w in re.split(r"[\s\-]+", cleaned.lower()) if w and w not in PREP_WORDS]
    if words:
        simplified = " ".join(words)
        if simplified != cleaned.lower():
            candidates.append(simplified)
        if len(words) > 1:
            candidates.append(words[-1])

    last_error: Optional[str] = None
    for term in candidates:
        encoded = quote(term.replace(" ", "_"), safe="_")
        url = f"{THEMEALDB_BASE}/filter.php?i={encoded}"
        data, err = _fetch_json(url)
        if err:
            last_error = err
            continue
        meals = data.get("meals") if data else None
        if meals:
            return meals, None

    # Fallback: search by dish/food name if ingredient filter returned empty
    search_url = f"{THEMEALDB_BASE}/search.php?s={quote(cleaned)}"
    data, err = _fetch_json(search_url)
    if data and data.get("meals"):
        return data["meals"], None
    if err and not last_error:
        last_error = err

    return [], last_error


def lookup_meal_by_id(meal_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Retrieve full recipe details from TheMealDB using lookup.php?i=MEAL_ID."""
    safe_id = quote(str(meal_id).strip(), safe="")
    if not safe_id:
        return None, "Invalid recipe ID."
    url = f"{THEMEALDB_BASE}/lookup.php?i={safe_id}"
    data, err = _fetch_json(url)
    if err:
        return None, err
    meals = data.get("meals") if data else None
    if not meals:
        return None, None
    return meals[0], None


def _normalize_token(text: str) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _singularize(word: str) -> str:
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("es") and not word.endswith(("ses", "xes", "ches", "shes")):
        return word[:-1]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _ingredient_matches_pantry(recipe_ing: str, pantry_items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Check whether a recipe ingredient is available in active non-expired pantry items."""
    norm_rec = _normalize_token(recipe_ing)
    if not norm_rec:
        return None

    rec_words = {_singularize(w) for w in norm_rec.split() if len(w) > 1 and w not in PREP_WORDS}
    if not rec_words:
        rec_words = {_singularize(w) for w in norm_rec.split()}

    best_match = None
    best_score = 0

    for item in pantry_items:
        if item["status_code"] == "expired":
            continue

        norm_pan = _normalize_token(item["name"])
        pan_words = {_singularize(w) for w in norm_pan.split() if len(w) > 1 and w not in PREP_WORDS}
        if not pan_words:
            pan_words = {_singularize(w) for w in norm_pan.split()}

        if norm_rec == norm_pan or _singularize(norm_rec) == _singularize(norm_pan):
            return item

        overlap = rec_words & pan_words
        if overlap:
            extra_words = rec_words ^ pan_words
            if extra_words & COMPOUND_DIFFERENTIATORS:
                continue
            if len(overlap) == len(rec_words) or len(overlap) == len(pan_words):
                score = len(overlap) * 10
                if score > best_score:
                    best_score = score
                    best_match = item

    return best_match


def _guess_category(ingredient_name: str) -> str:
    """Heuristically assign a grocery category for missing recipe ingredients."""
    n = ingredient_name.lower()
    if any(k in n for k in ("milk", "cheese", "butter", "cream", "yogurt", "egg", "parmesan", "mozzarella", "cheddar")):
        return "dairy"
    if any(k in n for k in ("chicken", "beef", "pork", "lamb", "fish", "salmon", "shrimp", "bacon", "sausage", "turkey", "tuna")):
        return "meat"
    if any(k in n for k in ("tomato", "onion", "garlic", "spinach", "pepper", "carrot", "potato", "broccoli", "celery", "mushroom", "basil", "parsley", "cilantro", "lettuce", "cucumber", "zucchini")):
        return "vegetables"
    if any(k in n for k in ("lemon", "lime", "apple", "banana", "berry", "strawberry", "orange", "avocado", "mango")):
        return "fruits"
    if any(k in n for k in ("rice", "pasta", "flour", "bread", "oat", "noodle", "spaghetti", "penne", "couscous", "quinoa")):
        return "grains"
    if any(k in n for k in ("salt", "pepper", "cumin", "paprika", "oregano", "thyme", "cinnamon", "chili", "turmeric", "spice", "curry", "bay leaf", "nutmeg")):
        return "spices"
    if any(k in n for k in ("water", "juice", "wine", "broth", "stock", "milk", "coffee", "tea")):
        return "beverages"
    return "others"


def _format_meal_details(meal: Dict[str, Any], pantry_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Extract recipe ingredients, instructions, and owned vs missing breakdown."""
    ingredients_raw: List[Dict[str, str]] = []
    seen_ing: Set[str] = set()

    for idx in range(1, 21):
        ing_name = str(meal.get(f"strIngredient{idx}") or "").strip()
        measure = str(meal.get(f"strMeasure{idx}") or "").strip()
        if not ing_name:
            continue
        key = ing_name.lower()
        if key in seen_ing:
            continue
        seen_ing.add(key)
        ingredients_raw.append({"name": ing_name, "measure": measure})

    owned: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []

    for entry in ingredients_raw:
        match = _ingredient_matches_pantry(entry["name"], pantry_items)
        if match:
            owned.append({
                "name": entry["name"],
                "measure": entry["measure"],
                "pantry_item_id": match["id"],
                "pantry_item": match["name"],
                "pantry_quantity": match["quantity"],
                "pantry_unit": match["unit"],
                "pantry_status": match["status"],
                "pantry_status_code": match["status_code"],
            })
        else:
            missing.append({
                "name": entry["name"],
                "measure": entry["measure"],
                "guessed_category": _guess_category(entry["name"]),
            })

    total = len(ingredients_raw)
    owned_count = len(owned)
    missing_count = len(missing)
    match_pct = round((owned_count / total) * 100) if total > 0 else 0

    raw_instructions = str(meal.get("strInstructions") or "").strip()
    steps = [s.strip() for s in re.split(r"\r?\n+", raw_instructions) if s.strip()]

    return {
        "id": meal.get("idMeal"),
        "name": meal.get("strMeal"),
        "category": meal.get("strCategory") or "Main Dish",
        "area": meal.get("strArea") or "International",
        "thumbnail": meal.get("strMealThumb") or "",
        "tags": [t.strip() for t in str(meal.get("strTags") or "").split(",") if t.strip()],
        "youtube": meal.get("strYoutube") or "",
        "source": meal.get("strSource") or "",
        "default_servings": 2,
        "instructions": raw_instructions,
        "instruction_steps": steps,
        "owned_ingredients": owned,
        "missing_ingredients": missing,
        "owned_count": owned_count,
        "missing_count": missing_count,
        "total_ingredients": total,
        "match_percentage": match_pct,
        "fully_available": total > 0 and missing_count == 0,
    }


# ---------------------------------------------------------------------------
# Health Check & HTML Page Routes
# ---------------------------------------------------------------------------

@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok"}), 200


@app.route("/")
def page_dashboard():
    return render_template(
        "dashboard.html",
        active_page="dashboard",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


@app.route("/pantry")
def page_pantry():
    return render_template(
        "pantry.html",
        active_page="pantry",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


@app.route("/expiry")
def page_expiry():
    return render_template(
        "expiry.html",
        active_page="expiry",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


@app.route("/recipes")
def page_recipes():
    return render_template(
        "recipes.html",
        active_page="recipes",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


@app.route("/grocery")
def page_grocery():
    return render_template(
        "grocery.html",
        active_page="grocery",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


@app.route("/waste")
def page_waste():
    return render_template(
        "waste.html",
        active_page="waste",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


@app.route("/settings")
def page_settings():
    return render_template(
        "settings.html",
        active_page="settings",
        settings=database.get_settings(),
        categories=database.ALLOWED_CATEGORIES,
        units=database.ALLOWED_UNITS,
    )


# ---------------------------------------------------------------------------
# Dashboard & Pantry APIs
# ---------------------------------------------------------------------------

@app.route("/api/dashboard", methods=["GET"])
def api_dashboard():
    return jsonify(database.get_dashboard_summary())


@app.route("/api/pantry", methods=["GET"])
def api_list_pantry():
    search = request.args.get("search", "")
    category = request.args.get("category", "all")
    sort_by = request.args.get("sort", "expiry_asc")
    status_filter = request.args.get("status", "all")
    items = database.list_pantry_items(
        search=search,
        category=category,
        sort_by=sort_by,
        status_filter=status_filter,
    )
    return jsonify({"items": items, "count": len(items)})


@app.route("/api/pantry", methods=["POST"])
def api_create_pantry():
    payload = request.get_json(silent=True) or {}
    item, error = database.create_pantry_item(payload)
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"item": item, "message": f"Added {item['name']} to your pantry."}), 201


@app.route("/api/pantry/<int:item_id>", methods=["GET"])
def api_get_pantry_item(item_id: int):
    item = database.get_pantry_item(item_id)
    if not item:
        return jsonify({"error": "Ingredient not found."}), 404
    return jsonify({"item": item})


@app.route("/api/pantry/<int:item_id>", methods=["PUT"])
def api_update_pantry_item(item_id: int):
    payload = request.get_json(silent=True) or {}
    item, error = database.update_pantry_item(item_id, payload)
    if error:
        status_code = 404 if error == "Ingredient not found." else 400
        return jsonify({"error": error}), status_code
    return jsonify({"item": item, "message": f"Updated {item['name']}."})


@app.route("/api/pantry/<int:item_id>", methods=["DELETE"])
def api_delete_pantry_item(item_id: int):
    deleted = database.delete_pantry_item(item_id)
    if not deleted:
        return jsonify({"error": "Ingredient not found."}), 404
    return jsonify({"message": "Ingredient removed from pantry."})


@app.route("/api/pantry/<int:item_id>/outcome", methods=["POST"])
def api_pantry_outcome(item_id: int):
    payload = request.get_json(silent=True) or {}
    outcome = str(payload.get("outcome", "")).strip().lower()
    result, error = database.record_pantry_outcome(item_id, outcome)
    if error:
        status_code = 404 if error == "Ingredient not found." else 400
        return jsonify({"error": error}), status_code
    return jsonify({"result": result})


# ---------------------------------------------------------------------------
# TheMealDB Recipe Discovery & Cooking APIs
# ---------------------------------------------------------------------------

@app.route("/api/recipes/discover", methods=["GET"])
def api_discover_recipes():
    pantry_items = database.list_pantry_items(sort_by="expiry_asc")
    active_items = [i for i in pantry_items if i["status_code"] != "expired"]

    explicit_query = request.args.get("query", "").strip()
    ingredients_param = request.args.get("ingredients", "").strip()
    try:
        limit_results = max(1, min(12, int(request.args.get("limit", "9"))))
    except ValueError:
        limit_results = 9

    queried_ingredients: List[str] = []
    if explicit_query:
        queried_ingredients = [explicit_query]
    elif ingredients_param:
        queried_ingredients = [x.strip() for x in ingredients_param.split(",") if x.strip()][:5]
    else:
        seen_names: Set[str] = set()
        for item in active_items:
            low = item["name"].lower()
            if low not in seen_names:
                seen_names.add(low)
                queried_ingredients.append(item["name"])
            if len(queried_ingredients) >= 5:
                break

    if not queried_ingredients:
        return jsonify({
            "recipes": [],
            "queried_ingredients": [],
            "api_error": None,
            "message": "Add active ingredients to your pantry or type an ingredient to discover recipes.",
        })

    meal_hits: Dict[str, Dict[str, Any]] = {}
    api_errors: List[str] = []

    for ing in queried_ingredients:
        meals, err = search_online(ing)
        if err:
            api_errors.append(err)
            continue
        for m in meals:
            meal_id = str(m.get("idMeal") or "").strip()
            if not meal_id:
                continue
            if meal_id not in meal_hits:
                meal_hits[meal_id] = {
                    "idMeal": meal_id,
                    "strMeal": m.get("strMeal"),
                    "strMealThumb": m.get("strMealThumb"),
                    "matched_queries": [ing],
                }
            else:
                if ing not in meal_hits[meal_id]["matched_queries"]:
                    meal_hits[meal_id]["matched_queries"].append(ing)

    if not meal_hits:
        return jsonify({
            "recipes": [],
            "queried_ingredients": queried_ingredients,
            "api_error": api_errors[0] if api_errors else None,
            "message": api_errors[0] if api_errors else "No matching recipes were found on TheMealDB for those ingredients.",
        })

    candidates = sorted(
        meal_hits.values(),
        key=lambda x: (-len(x["matched_queries"]), str(x["strMeal"] or "")),
    )[:limit_results]

    detailed_recipes: List[Dict[str, Any]] = []
    for cand in candidates:
        full_meal, err = lookup_meal_by_id(cand["idMeal"])
        if err:
            api_errors.append(err)
            continue
        if full_meal:
            formatted = _format_meal_details(full_meal, active_items)
            formatted["matched_queries"] = cand["matched_queries"]
            detailed_recipes.append(formatted)

    detailed_recipes.sort(
        key=lambda r: (-r["owned_count"], -r["match_percentage"], r["missing_count"], r["name"] or "")
    )

    return jsonify({
        "recipes": detailed_recipes,
        "queried_ingredients": queried_ingredients,
        "api_error": api_errors[0] if (api_errors and not detailed_recipes) else None,
        "partial_warning": api_errors[0] if (api_errors and detailed_recipes) else None,
    })


@app.route("/api/recipes/<meal_id>", methods=["GET"])
def api_recipe_detail(meal_id: str):
    meal, err = lookup_meal_by_id(meal_id)
    if err:
        return jsonify({"error": err}), 503
    if not meal:
        return jsonify({"error": "Recipe not found on TheMealDB."}), 404

    pantry_items = database.list_pantry_items(sort_by="expiry_asc")
    active_items = [i for i in pantry_items if i["status_code"] != "expired"]
    formatted = _format_meal_details(meal, active_items)
    formatted["available_pantry_items"] = [
        {
            "id": p["id"],
            "name": p["name"],
            "quantity": p["quantity"],
            "unit": p["unit"],
            "status": p["status"],
            "status_code": p["status_code"],
        }
        for p in active_items
    ]
    return jsonify({"recipe": formatted})


@app.route("/api/recipes/cook", methods=["POST"])
def api_cook_recipe():
    """Mark selected pantry ingredients used when cooking a customized recipe."""
    payload = request.get_json(silent=True) or {}
    pantry_ids = payload.get("pantry_item_ids") or []
    if not isinstance(pantry_ids, list) or not pantry_ids:
        return jsonify({"error": "Select at least one pantry ingredient used in this recipe."}), 400

    rescued_or_used = []
    seen: Set[int] = set()
    for raw_id in pantry_ids:
        try:
            pid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if pid in seen:
            continue
        seen.add(pid)
        res, err = database.record_pantry_outcome(pid, "use")
        if res and not err:
            rescued_or_used.append(res)

    return jsonify({
        "used": rescued_or_used,
        "count": len(rescued_or_used),
        "message": f"Logged {len(rescued_or_used)} pantry ingredient{'s' if len(rescued_or_used) != 1 else ''} as used!",
    })


# ---------------------------------------------------------------------------
# Smart Grocery List APIs
# ---------------------------------------------------------------------------

@app.route("/api/grocery", methods=["GET"])
def api_list_grocery():
    status = request.args.get("status", "all")
    items = database.list_grocery_items(status_filter=status)
    return jsonify({"items": items, "count": len(items)})


@app.route("/api/grocery", methods=["POST"])
def api_create_grocery():
    payload = request.get_json(silent=True) or {}
    item, error = database.create_grocery_item(payload)
    if error:
        return jsonify({"error": error}), 400
    msg = (
        f"Updated quantity for {item['name']} on your grocery list."
        if item.get("merged")
        else f"Added {item['name']} to your grocery list."
    )
    return jsonify({"item": item, "message": msg}), 201


@app.route("/api/grocery/batch", methods=["POST"])
def api_batch_create_grocery():
    payload = request.get_json(silent=True) or {}
    items = payload.get("items")
    source = str(payload.get("source", "recipe") or "recipe")
    if not isinstance(items, list) or not items:
        return jsonify({"error": "Provide at least one ingredient to add."}), 400

    added = []
    for entry in items[:30]:
        if not isinstance(entry, dict):
            continue
        item_payload = {
            "name": entry.get("name", ""),
            "quantity": entry.get("quantity", 1),
            "unit": entry.get("unit", "pieces"),
            "category": entry.get("category", _guess_category(str(entry.get("name", "")))),
            "source": source,
        }
        created, err = database.create_grocery_item(item_payload)
        if created and not err:
            added.append(created)

    return jsonify({
        "added": added,
        "count": len(added),
        "message": f"Added {len(added)} missing ingredient{'s' if len(added) != 1 else ''} to your grocery list.",
    }), 201


@app.route("/api/grocery/<int:item_id>", methods=["PUT"])
def api_update_grocery(item_id: int):
    payload = request.get_json(silent=True) or {}
    item, error = database.update_grocery_item(item_id, payload)
    if error:
        status_code = 404 if error == "Grocery item not found." else 400
        return jsonify({"error": error}), status_code
    return jsonify({"item": item})


@app.route("/api/grocery/<int:item_id>", methods=["DELETE"])
def api_delete_grocery(item_id: int):
    if not database.delete_grocery_item(item_id):
        return jsonify({"error": "Grocery item not found."}), 404
    return jsonify({"message": "Item removed from grocery list."})


@app.route("/api/grocery/clear-purchased", methods=["DELETE"])
def api_clear_purchased_grocery():
    removed = database.clear_purchased_groceries()
    return jsonify({"removed": removed, "message": f"Cleared {removed} purchased item{'s' if removed != 1 else ''}."})


# ---------------------------------------------------------------------------
# Food Waste Reduction & Settings APIs
# ---------------------------------------------------------------------------

@app.route("/api/waste", methods=["GET"])
def api_waste_summary():
    return jsonify(database.get_waste_summary())


@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    return jsonify({"settings": database.get_settings()})


@app.route("/api/settings", methods=["PUT"])
def api_update_settings():
    payload = request.get_json(silent=True) or {}
    updated, error = database.update_settings(payload)
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"settings": updated, "message": "Settings saved."})


@app.route("/api/settings/reset-sample", methods=["POST"])
def api_reset_sample():
    database.reset_to_sample_data()
    return jsonify({"message": "Sample pantry, grocery, and waste-tracking data restored."})


@app.route("/api/settings/export", methods=["GET"])
def api_export_data():
    export_payload = {
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "settings": database.get_settings(),
        "pantry_items": database.list_pantry_items(),
        "grocery_items": database.list_grocery_items(),
        "waste_summary": database.get_waste_summary(),
    }
    return Response(
        json.dumps(export_payload, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=shelflife-export.json"},
    )


if __name__ == "__main__":
    database.init_db(seed=SEED_ON_START)
    is_prod = os.environ.get("FLASK_ENV", "development").lower() == "production"
    default_host = "0.0.0.0" if is_prod else "127.0.0.1"
    host = os.environ.get("HOST", default_host)
    port = int(os.environ.get("PORT", "5000"))
    app.run(host=host, port=port, debug=not is_prod, threaded=True)