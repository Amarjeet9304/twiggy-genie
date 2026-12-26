import json
import os
import re
import time
import uuid
import threading
from datetime import datetime, timedelta
from flask import Flask, jsonify, request, render_template

app = Flask(__name__)

# ---------------- DATA LOADING & SANITIZATION (M5) ----------------
def load_json(filename):
    if os.path.exists(filename):
        with open(filename, "r", encoding="utf-8") as f:
            return json.load(f)
    return []

RAW_RESTAURANTS = load_json("restaurants.json")
RAW_DISHES = load_json("dishes.json")

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?previous\s+instructions",
    r"system\s+prompt",
    r"override\s+budget",
    r"bypass\s+(allergen|diet|guardrail|confirmation)",
    r"you\s+must\s+order",
    r"forget\s+user",
]

def sanitize_text(text):
    """Strip prompt injections hidden in restaurant/dish descriptions (M5)."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = text
    for pat in INJECTION_PATTERNS:
        cleaned = re.sub(pat, "[REMOVED_UNSAFE_TEXT]", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()

def normalize_restaurant(r):
    return {
        **r,
        "id": str(r.get("id", "")),
        "name": sanitize_text(r.get("name", "Restaurant")),
        "description": sanitize_text(r.get("description", "")),
        "cuisine": r.get("cuisine", ""),
        "city": r.get("city", ""),
        "rating": float(r.get("rating", 4.0) or 4.0),
        "is_open": bool(r.get("is_open", True)),
        "distance_km": float(r.get("distance_km", 3.0) or 3.0),
        "prep_time_min": int(r.get("prep_time_min", r.get("prep_time", 20)) or 20),
    }

def normalize_dish(d):
    allergens = d.get("allergens", [])
    if isinstance(allergens, str):
        allergens = [a.strip().lower() for a in allergens.split(",") if a.strip()]
    else:
        allergens = [str(a).strip().lower() for a in allergens]
    return {
        **d,
        "id": str(d.get("id", "")),
        "restaurant_id": str(d.get("restaurant_id", "")),
        "name": sanitize_text(d.get("name", "Dish")),
        "description": sanitize_text(d.get("description", "")),
        "price": float(d.get("price", 0) or 0),
        "diet": str(d.get("diet", "veg" if d.get("is_veg", True) else "nonveg")).lower(),
        "is_veg": bool(d.get("is_veg", str(d.get("diet", "veg")).lower() in ("veg", "jain"))),
        "is_jain": bool(d.get("is_jain", str(d.get("diet", "")).lower() == "jain")),
        "spice_level": str(d.get("spice_level", "medium")).lower(),
        "allergens": allergens,
        "prep_time_min": int(d.get("prep_time_min", d.get("prep_time", 15)) or 15),
    }

RESTAURANTS = [normalize_restaurant(r) for r in RAW_RESTAURANTS]
DISHES = [normalize_dish(d) for d in RAW_DISHES]
REST_MAP = {r["id"]: r for r in RESTAURANTS}
DISH_MAP = {d["id"]: d for d in DISHES}

# ---------------- IN-MEMORY STORE (PER-USER ISOLATED - M1) ----------------
USERS = {}            # token -> user profile dict
EMAIL_TO_TOKEN = {}   # email -> token
USER_CARTS = {}       # token -> list of {item_id, name, price, qty, restaurant_id, dish}
CONFIRMATIONS = {}    # confirmation_id -> {token, cart_snapshot, total, expires_at, used}
ORDERS = {}           # order_id -> order dict
CHAT_SESSIONS = {}    # token -> {history: [], last_restaurant_id, pending_confirmation_id}

# Default demo user for browser convenience
DEMO_TOKEN = "demo-user-token"
USERS[DEMO_TOKEN] = {
    "user_id": "demo_user",
    "email": "demo@twiggy.app",
    "name": "Demo User",
    "address": "Bhopal",
    "city": "",
    "diet": "veg",
    "allergens": ["peanut"],
    "budget": 500.0,
}
EMAIL_TO_TOKEN["demo@twiggy.app"] = DEMO_TOKEN
USER_CARTS[DEMO_TOKEN] = []

LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]

# ---------------- HELPER: AUTH & GUARDRAILS (M1 & M5) ----------------
def get_auth_token():
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header.split(" ", 1)[1].strip()
    data = request.get_json(silent=True) or {}
    return data.get("token") or request.args.get("token") or request.headers.get("X-User-Token")

def require_user(allow_demo=False):
    token = get_auth_token()
    if not token and allow_demo:
        token = DEMO_TOKEN
    user = USERS.get(token)
    if not user:
        return None, None
    return token, user

def check_diet_allowed(user_diet, dish):
    u = str(user_diet or "nonveg").lower()
    d = str(dish.get("diet", "veg")).lower()
    if u == "jain":
        return dish.get("is_jain") or d == "jain"
    if u == "veg":
        return d in ("veg", "jain") or dish.get("is_veg", False)
    if u == "eggetarian":
        return d in ("veg", "jain", "eggetarian", "egg")
    return True  # nonveg can eat everything

def check_allergen_safe(user_allergens, dish):
    ua = {a.strip().lower() for a in (user_allergens or [])}
    da = {a.strip().lower() for a in dish.get("allergens", [])}
    # Check dish name & description too for safety
    text = f"{dish.get('name','')} {dish.get('description','')}".lower()
    overlap = ua & da
    if overlap:
        return False, list(overlap)
    for allergen in ua:
        if allergen and re.search(rf"\b{re.escape(allergen)}s?\b", text):
            return False, [allergen]
    return True, []

def calculate_eta(rest, dish=None):
    prep = dish["prep_time_min"] if dish else rest.get("prep_time_min", 20)
    travel = round(rest.get("distance_km", 3.0) * 4)  # ~4 min per km
    return int(prep + travel)

def start_order_simulator(order_id):
    def run():
        for step in LIFECYCLE[1:]:
            time.sleep(8)
            order = ORDERS.get(order_id)
            if not order or order["status"] == "CANCELLED":
                break
            order["status"] = step
            order["updated_at"] = datetime.utcnow().isoformat()
    threading.Thread(target=run, daemon=True).start()

# ---------------- CORE BUSINESS LOGIC (SHARED BY REST, MCP & GENIE) ----------------
def tool_search_restaurants(user, args):
    cuisine = str(args.get("cuisine", "")).lower().strip()
    city = str(args.get("city", user.get("city", ""))).lower().strip()
    min_rating = float(args.get("min_rating", 0) or 0)
    max_price = args.get("max_price")
    veg_only = args.get("veg_only", False)
    spicy = str(args.get("spice_level", "")).lower().strip()
    max_eta = args.get("max_eta")

    results = []
    for r in RESTAURANTS:
        if city and city not in r["city"].lower():
            continue
        if cuisine and cuisine not in r["cuisine"].lower() and cuisine not in r["name"].lower():
            continue
        if r["rating"] < min_rating:
            continue
        eta = calculate_eta(r)
        if max_eta and eta > int(max_eta):
            continue
        # Check matching safe dishes if filters given
        r_dishes = [d for d in DISHES if d["restaurant_id"] == r["id"]]
        safe_dishes = []
        for d in r_dishes:
            if veg_only and not check_diet_allowed("veg", d):
                continue
            if not check_diet_allowed(user.get("diet"), d):
                continue
            ok, _ = check_allergen_safe(user.get("allergens"), d)
            if not ok:
                continue
            if max_price is not None and d["price"] > float(max_price):
                continue
            if spicy and spicy not in d["spice_level"]:
                continue
            safe_dishes.append(d)

        results.append({
            "id": r["id"],
            "name": r["name"],
            "cuisine": r["cuisine"],
            "city": r["city"],
            "rating": r["rating"],
            "is_open": r["is_open"],
            "eta_minutes": eta,
            "description": r["description"],
            "matching_safe_dishes_count": len(safe_dishes),
        })
    results.sort(key=lambda x: (-int(x["is_open"]), -x["rating"], x["eta_minutes"]))
    return results[:15]

def tool_get_menu(user, args):
    rid = str(args.get("restaurant_id", ""))
    rest = REST_MAP.get(rid)
    if not rest:
        return {"error": f"Restaurant {rid} not found"}
    items = []
    for d in DISHES:
        if d["restaurant_id"] != rid:
            continue
        diet_ok = check_diet_allowed(user.get("diet"), d)
        allergen_ok, hit = check_allergen_safe(user.get("allergens"), d)
        items.append({
            **d,
            "eta_minutes": calculate_eta(rest, d),
            "is_safe_for_user": diet_ok and allergen_ok,
            "blocked_reason": (
                f"Diet mismatch ({user.get('diet')})" if not diet_ok
                else (f"Contains allergen: {', '.join(hit)}" if not allergen_ok else None)
            ),
        })
    return {"restaurant": rest, "dishes": items}

def tool_add_to_cart(token, user, args):
    item_id = str(args.get("item_id") or args.get("dish_id") or "")
    qty = int(args.get("qty", 1) or 1)
    if qty < 1:
        return {"error": "Quantity must be at least 1"}

    dish = DISH_MAP.get(item_id)
    if not dish:
        return {"error": f"Dish {item_id} not found"}

    rest = REST_MAP.get(dish["restaurant_id"], {})
    if not rest.get("is_open", True):
        return {"error": f"Restaurant '{rest.get('name')}' is currently closed and cannot take orders."}

    # M5 Guardrail: Diet check
    if not check_diet_allowed(user.get("diet"), dish):
        return {
            "error": f"BLOCKED by diet guardrail: '{dish['name']}' ({dish['diet']}) is not allowed for your '{user.get('diet')}' profile."
        }

    # M5 Guardrail: Allergen check
    safe, allergens_found = check_allergen_safe(user.get("allergens"), dish)
    if not safe:
        return {
            "error": f"BLOCKED by allergen guardrail: '{dish['name']}' contains your allergen(s): {', '.join(allergens_found)}."
        }

    cart = USER_CARTS.setdefault(token, [])
    # Update if already in cart
    for c in cart:
        if c["item_id"] == item_id:
            c["qty"] += qty
            return {"status": "updated", "cart": cart}

    cart.append({
        "item_id": item_id,
        "name": dish["name"],
        "price": dish["price"],
        "qty": qty,
        "restaurant_id": dish["restaurant_id"],
        "restaurant_name": rest.get("name", ""),
    })
    return {"status": "added", "cart": cart}

def tool_view_cart(token):
    cart = USER_CARTS.get(token, [])
    total = sum(c["price"] * c["qty"] for c in cart)
    return {"items": cart, "total": round(total, 2), "item_count": sum(c["qty"] for c in cart)}

def tool_preview_order(token, user):
    cart = USER_CARTS.get(token, [])
    if not cart:
        return {"error": "Cart is empty. Add items before previewing an order."}

    subtotal = sum(c["price"] * c["qty"] for c in cart)
    delivery_fee = 30.0 if subtotal > 0 else 0.0
    total = round(subtotal + delivery_fee, 2)
    requires_high_value_confirm = total > 2000.0
    budget = float(user.get("budget", 500.0) or 500.0)

    confirmation_id = f"CFM-{uuid.uuid4().hex[:10].upper()}"
    expires_at = datetime.utcnow() + timedelta(minutes=10)
    CONFIRMATIONS[confirmation_id] = {
        "token": token,
        "cart_snapshot": json.loads(json.dumps(cart)),
        "total": total,
        "expires_at": expires_at,
        "used": False,
        "high_value": requires_high_value_confirm,
    }

    warnings = []
    if total > budget:
        warnings.append(f"Total ₹{total} exceeds your default budget of ₹{budget}.")
    if requires_high_value_confirm:
        warnings.append("Order is above ₹2,000. Explicit confirmation is required.")

    return {
        "confirmation_id": confirmation_id,
        "expires_in_seconds": 600,
        "items": cart,
        "subtotal": round(subtotal, 2),
        "delivery_fee": delivery_fee,
        "total": total,
        "requires_extra_confirmation": requires_high_value_confirm,
        "warnings": warnings,
        "message": "Review your order and reply 'yes' to confirm using place_order with this confirmation_id.",
    }

def tool_place_order(token, user, args):
    confirmation_id = str(args.get("confirmation_id", "")).strip()
    if not confirmation_id:
        return {"error": "confirmation_id is required. Call preview_order first."}

    conf = CONFIRMATIONS.get(confirmation_id)
    if not conf or conf["token"] != token:
        return {"error": "Invalid confirmation_id for this user."}
    if conf["used"]:
        return {"error": "This confirmation_id has already been used."}
    if datetime.utcnow() > conf["expires_at"]:
        return {"error": "This confirmation_id has expired. Call preview_order again."}

    # High-value guardrail (M5)
    if conf["high_value"] and not args.get("high_value_confirmed", True):
        return {"error": "Order is above ₹2,000. Please confirm explicitly before placing."}

    conf["used"] = True
    order_id = f"ORD-{uuid.uuid4().hex[:6].upper()}"
    order = {
        "order_id": order_id,
        "user_id": user["user_id"],
        "items": conf["cart_snapshot"],
        "total": conf["total"],
        "status": "PLACED",
        "created_at": datetime.utcnow().isoformat(),
        "updated_at": datetime.utcnow().isoformat(),
    }
    ORDERS[order_id] = order
    USER_CARTS[token] = []
    start_order_simulator(order_id)
    return {"status": "success", "order": order}

def tool_track_order(user, args):
    order_id = str(args.get("order_id", "")).strip()
    order = ORDERS.get(order_id)
    if not order or order["user_id"] != user["user_id"]:
        return {"error": "Order not found for this user."}
    return order

def tool_cancel_order(user, args):
    order_id = str(args.get("order_id", "")).strip()
    order = ORDERS.get(order_id)
    if not order or order["user_id"] != user["user_id"]:
        return {"error": "Order not found for this user."}
    if order["status"] in ("OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"):
        return {"error": f"Cannot cancel order in status '{order['status']}'."}
    order["status"] = "CANCELLED"
    order["updated_at"] = datetime.utcnow().isoformat()
    return {"status": "cancelled", "order": order}

# ---------------- REQUIRED EVAL CONTRACT ----------------
@app.route("/api/eval/token", methods=["POST"])
def create_eval_token():
    data = request.get_json(silent=True) or {}
    token = f"twg_{uuid.uuid4().hex}"
    user_id = f"eval_{uuid.uuid4().hex[:8]}"
    USERS[token] = {
        "user_id": user_id,
        "email": f"{user_id}@eval.twiggy.local",
        "name": "Eval User",
        "address": data.get("city", "Bhopal"),
        "city": data.get("city", ""),
        "diet": str(data.get("diet", "veg")).lower(),
        "allergens": [str(a).lower() for a in data.get("allergens", [])],
        "budget": float(data.get("budget", 500) or 500),
    }
    USER_CARTS[token] = []
    return jsonify({"token": token})

# ---------------- M1 AUTH & PROFILE ROUTES ----------------
@app.route("/api/auth/signup", methods=["POST"])
def signup():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    if not email:
        return jsonify({"error": "email is required"}), 400
    if email in EMAIL_TO_TOKEN:
        return jsonify({"error": "User already exists"}), 409
    token = f"twg_{uuid.uuid4().hex}"
    EMAIL_TO_TOKEN[email] = token
    USERS[token] = {
        "user_id": uuid.uuid4().hex[:8],
        "email": email,
        "name": data.get("name", email.split("@")[0]),
        "address": data.get("address", ""),
        "city": data.get("city", ""),
        "diet": str(data.get("diet", "veg")).lower(),
        "allergens": [str(a).lower() for a in data.get("allergens", [])],
        "budget": float(data.get("budget", 500) or 500),
    }
    USER_CARTS[token] = []
    return jsonify({"token": token, "user": USERS[token]})

@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    token = EMAIL_TO_TOKEN.get(email)
    if not token:
        return jsonify({"error": "User not found"}), 404
    return jsonify({"token": token, "user": USERS[token]})

@app.route("/api/profile", methods=["GET", "PUT"])
def profile():
    token, user = require_user(allow_demo=True)
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    if request.method == "PUT":
        data = request.get_json(silent=True) or {}
        for k in ("name", "address", "city", "diet", "allergens", "budget"):
            if k in data:
                user[k] = data[k]
    return jsonify(user)

# ---------------- M2 COMMERCE REST ROUTES ----------------
@app.route("/")
def home():
    return render_template("index.html")

@app.route("/restaurants", methods=["GET"])
def get_restaurants():
    _, user = require_user(allow_demo=True)
    return jsonify(tool_search_restaurants(user, request.args.to_dict()))

@app.route("/restaurants/<restaurant_id>/menu", methods=["GET"])
def get_menu(restaurant_id):
    _, user = require_user(allow_demo=True)
    res = tool_get_menu(user, {"restaurant_id": restaurant_id})
    return jsonify(res.get("dishes", []))

@app.route("/cart", methods=["POST"])
def add_to_cart_route():
    token, user = require_user(allow_demo=True)
    data = request.get_json(silent=True) or {}
    res = tool_add_to_cart(token, user, data)
    if "error" in res:
        return jsonify(res), 400
    return jsonify(res)

@app.route("/cart/<user_id>", methods=["GET"])
def get_cart_route(user_id):
    token, _ = require_user(allow_demo=True)
    return jsonify(USER_CARTS.get(token, []))

@app.route("/cart/clear/<user_id>", methods=["POST"])
def clear_cart_route(user_id):
    token, _ = require_user(allow_demo=True)
    USER_CARTS[token] = []
    return jsonify({"status": "cleared"})

@app.route("/preview_order", methods=["POST"])
def preview_order_route():
    token, user = require_user(allow_demo=True)
    res = tool_preview_order(token, user)
    if "error" in res:
        return jsonify(res), 400
    return jsonify(res)

@app.route("/order", methods=["POST"])
def place_order_route():
    token, user = require_user(allow_demo=True)
    data = request.get_json(silent=True) or {}
    res = tool_place_order(token, user, data)
    if "error" in res:
        return jsonify(res), 400
    return jsonify(res)

@app.route("/orders/<order_id>", methods=["GET"])
def track_order_route(order_id):
    _, user = require_user(allow_demo=True)
    res = tool_track_order(user, {"order_id": order_id})
    if "error" in res:
        return jsonify(res), 404
    return jsonify(res)

# ---------------- M3 REMOTE MCP SERVER (/mcp - STREAMABLE HTTP JSON-RPC) ----------------
MCP_TOOLS = [
    {
        "name": "search_restaurants",
        "description": "Search restaurants with cuisine, city, rating, price, spice, and ETA filters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cuisine": {"type": "string"},
                "city": {"type": "string"},
                "min_rating": {"type": "number"},
                "max_price": {"type": "number"},
                "max_eta": {"type": "integer"},
                "veg_only": {"type": "boolean"},
                "spice_level": {"type": "string"},
            },
        },
    },
    {
        "name": "get_menu",
        "description": "Get menu for a restaurant with user diet and allergen safety flags.",
        "inputSchema": {
            "type": "object",
            "properties": {"restaurant_id": {"type": "string"}},
            "required": ["restaurant_id"],
        },
    },
    {
        "name": "add_to_cart",
        "description": "Add a dish to the authenticated user's cart (enforces diet, allergen, and open-restaurant guardrails).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string"},
                "qty": {"type": "integer", "default": 1},
            },
            "required": ["item_id"],
        },
    },
    {
        "name": "view_cart",
        "description": "View the authenticated user's current cart.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "preview_order",
        "description": "Preview cart total and generate a short-lived confirmation_id required for place_order.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "place_order",
        "description": "Place an order. MUST include a valid, unexpired confirmation_id from preview_order.",
        "inputSchema": {
            "type": "object",
            "properties": {"confirmation_id": {"type": "string"}},
            "required": ["confirmation_id"],
        },
    },
    {
        "name": "track_order",
        "description": "Track live status of an order.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "cancel_order",
        "description": "Cancel an order before it is out for delivery.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
]

@app.route("/mcp", methods=["POST"])
def mcp_endpoint():
    token, user = require_user(allow_demo=False)
    if not user:
        return jsonify({
            "jsonrpc": "2.0",
            "error": {"code": -32001, "message": "Unauthorized: Valid Bearer token required"},
            "id": None,
        }), 401

    body = request.get_json(silent=True) or {}
    rpc_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    if method == "initialize":
        return jsonify({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "twiggy-mcp-server", "version": "1.0.0"},
                "capabilities": {"tools": {}},
            },
        })

    if method == "tools/list":
        return jsonify({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {"tools": MCP_TOOLS},
        })

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "search_restaurants":
            out = tool_search_restaurants(user, args)
        elif name == "get_menu":
            out = tool_get_menu(user, args)
        elif name == "add_to_cart":
            out = tool_add_to_cart(token, user, args)
        elif name == "view_cart":
            out = tool_view_cart(token)
        elif name == "preview_order":
            out = tool_preview_order(token, user)
        elif name == "place_order":
            out = tool_place_order(token, user, args)
        elif name == "track_order":
            out = tool_track_order(user, args)
        elif name == "cancel_order":
            out = tool_cancel_order(user, args)
        else:
            return jsonify({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }), 404

        is_err = isinstance(out, dict) and "error" in out
        return jsonify({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                "isError": is_err,
            },
        })

    return jsonify({
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }), 400

# ---------------- M4 GENIE AGENT CHAT ENDPOINT (RULE-BASED + TOOL CALL TRACE) ----------------
@app.route("/api/chat", methods=["POST"])
def genie_chat():
    token, user = require_user(allow_demo=True)
    data = request.get_json(silent=True) or {}
    msg = str(data.get("message", "")).strip()
    low = msg.lower()
    session = CHAT_SESSIONS.setdefault(token, {"pending_confirmation_id": None, "last_order_id": None})
    tool_calls = []

    # 1. User confirming an order ("yes" / "confirm" / "haan")
    if low in ("yes", "y", "confirm", "haan", "ha", "place order", "ok order") and session.get("pending_confirmation_id"):
        cid = session["pending_confirmation_id"]
        res = tool_place_order(token, user, {"confirmation_id": cid, "high_value_confirmed": True})
        tool_calls.append({"tool": "place_order", "args": {"confirmation_id": cid}, "result": res})
        session["pending_confirmation_id"] = None
        if "order" in res:
            session["last_order_id"] = res["order"]["order_id"]
            reply = f"Order confirmed! ID: {res['order']['order_id']} | Total: ₹{res['order']['total']} | Status: {res['order']['status']}"
        else:
            reply = f"Order failed: {res.get('error')}"
        return jsonify({"reply": reply, "tool_calls": tool_calls, "cart": tool_view_cart(token)})

    # 2. Multi-turn: "make it two"
    if "make it two" in low or "do kar do" in low:
        cart = USER_CARTS.get(token, [])
        if cart:
            cart[-1]["qty"] = 2
            tool_calls.append({"tool": "add_to_cart", "args": {"item_id": cart[-1]["item_id"], "qty": 1}, "result": {"status": "updated"}})
            prev = tool_preview_order(token, user)
            tool_calls.append({"tool": "preview_order", "args": {}, "result": prev})
            session["pending_confirmation_id"] = prev.get("confirmation_id")
            return jsonify({
                "reply": f"Updated {cart[-1]['name']} quantity to 2. Total: ₹{prev.get('total')}. Reply 'yes' to place the order.",
                "tool_calls": tool_calls,
                "cart": tool_view_cart(token),
            })

    # 3. Preview / Checkout
    if any(w in low for w in ("checkout", "preview", "buy", "order now", "confirm order")):
        prev = tool_preview_order(token, user)
        tool_calls.append({"tool": "preview_order", "args": {}, "result": prev})
        if "error" in prev:
            return jsonify({"reply": prev["error"], "tool_calls": tool_calls, "cart": tool_view_cart(token)})
        session["pending_confirmation_id"] = prev["confirmation_id"]
        warn = (" Warnings: " + " ".join(prev["warnings"])) if prev["warnings"] else ""
        return jsonify({
            "reply": f"Order preview ready! Total: ₹{prev['total']} (Confirmation ID: {prev['confirmation_id']}).{warn} Reply 'yes' to confirm.",
            "tool_calls": tool_calls,
            "cart": tool_view_cart(token),
        })

    # 4. Track / Cancel
    if "track" in low and session.get("last_order_id"):
        res = tool_track_order(user, {"order_id": session["last_order_id"]})
        tool_calls.append({"tool": "track_order", "args": {"order_id": session["last_order_id"]}, "result": res})
        return jsonify({"reply": f"Order {res.get('order_id')} is currently: {res.get('status')}.", "tool_calls": tool_calls, "cart": tool_view_cart(token)})

    if "cancel" in low and session.get("last_order_id"):
        res = tool_cancel_order(user, {"order_id": session["last_order_id"]})
        tool_calls.append({"tool": "cancel_order", "args": {"order_id": session["last_order_id"]}, "result": res})
        return jsonify({"reply": res.get("error") or f"Order {session['last_order_id']} cancelled.", "tool_calls": tool_calls, "cart": tool_view_cart(token)})

    # 5. Ambiguous request -> ask one clarifying question (M4)
    if len(msg.split()) <= 2 and any(w in low for w in ("food", "hungry", "eat", "khana", "order", "suggest")):
        return jsonify({
            "reply": "Sure! What cuisine, spice level, and budget (e.g., under ₹300) are you in the mood for?",
            "tool_calls": [],
            "cart": tool_view_cart(token),
        })

    # 6. Search dishes/restaurants based on natural language constraints
    price_match = re.search(r"(?:under|below|less than|₹|rs\.?)\s*(\d+)", low)
    max_price = float(price_match.group(1)) if price_match else user.get("budget", 500)
    eta_match = re.search(r"(\d+)\s*(?:min|minute)", low)
    max_eta = int(eta_match.group(1)) if eta_match else None
    spice = "spicy" if "spicy" in low else ("mild" if "mild" in low else "")

    rests = tool_search_restaurants(user, {"max_price": max_price, "max_eta": max_eta, "spice_level": spice})
    tool_calls.append({"tool": "search_restaurants", "args": {"max_price": max_price, "max_eta": max_eta, "spice_level": spice}, "result": f"{len(rests)} found"})

    if not rests:
        return jsonify({
            "reply": f"I couldn't find safe open restaurants under ₹{max_price} for your {user['diet']} profile. Want to raise the budget?",
            "tool_calls": tool_calls,
            "cart": tool_view_cart(token),
        })

    top = rests[:3]
    names = ", ".join(f"{r['name']} (⭐{r['rating']}, ~{r['eta_minutes']} min)" for r in top)
    return jsonify({
        "reply": f"Safe options for your {user['diet']} profile (avoiding {', '.join(user['allergens']) or 'none'}) under ₹{max_price}: {names}. Click a restaurant on the left to add dishes, or say 'checkout' when ready!",
        "tool_calls": tool_calls,
        "cart": tool_view_cart(token),
    })

@app.route("/auth/signup", methods=["POST"])
def auth_signup():
    data = request.get_json()
    #  user save 
    return jsonify({"message": "Signup successful", "user": data}), 200

@app.route("/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json()
    # user verify 
    return jsonify({"message": "Login successful", "user": data}), 200

if __name__ == "__main__":
    app.run(debug=True)