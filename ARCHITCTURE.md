# Twiggy Genie — Architecture

## 1. Overview
Twiggy Genie consists of three connected parts built on a single Flask backend (`app.py`):
- **Commerce API:** Serves restaurants, menus, per-user carts, and orders with a background order-status simulator (`PLACED` -> `ACCEPTED` -> `PREPARING` -> `OUT_FOR_DELIVERY` -> `DELIVERED`).
- **Remote MCP Server (`/mcp`):** Streamable HTTP JSON-RPC endpoint protected by per-user Bearer tokens. Exposes `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, and `cancel_order`.
- **Genie Web App (`templates/index.html`):** Chat interface showing tool-call traces alongside a live cart panel.

## 2. Why `confirmation_id` lives in code
`preview_order` generates a single-use, 10-minute expiring `confirmation_id` stored on the server. `place_order` rejects any request missing a valid, unexpired ID belonging to that user. This ensures an AI agent can never skip confirmation or accidentally place an order.

## 3. Code-level Guardrails (M5)
- **Diet & Allergens:** Enforced inside `add_to_cart` before anything enters the cart.
- **Closed Restaurants:** Blocked inside `add_to_cart`.
- **Budget & High-Value (>₹2,000):** Flagged during `preview_order` and require explicit confirmation.
- **Prompt Injection Defense:** Restaurant and dish descriptions are sanitized on load using regex filtering (`sanitize_text`).

## 4. Getting a Test Token (for automated tests & MCP)
Send a POST request to `/api/eval/token`:
```bash
curl -X POST [http://127.0.0.1:5000/api/eval/token](http://127.0.0.1:5000/api/eval/token) \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"","budget":500}'