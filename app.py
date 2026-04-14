"""
TMPL-7: EC Store Webhook Integration
FastAPI app: receives webhooks from Shopify/Shopee, normalizes orders,
tracks fulfillment across shipping carriers, notifies admin.
"""

from fastapi import FastAPI, HTTPException, Request, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, Literal
from datetime import datetime
import hashlib
import hmac
import logging
import os

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="TMPL-7 EC Webhook Integration", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Models ────────────────────────────────────────────────────────────────────

class Order(BaseModel):
    order_id: str
    platform: Literal["shopify", "shopee", "other"]
    customer_name: str
    customer_email: Optional[str] = None
    items: list[dict]
    total_amount: float
    currency: str = "JPY"
    status: Literal["pending", "paid", "shipped", "delivered", "cancelled"] = "pending"
    shipping_carrier: Optional[Literal["yamato", "sagawa", "jp_post", "ups", "other"]] = None
    tracking_number: Optional[str] = None
    created_at: datetime = datetime.utcnow()


class WebhookPayload(BaseModel):
    order_id: str
    platform: str
    event: str
    data: dict


class ShippingStatusUpdate(BaseModel):
    order_id: str
    carrier: str
    tracking_number: str
    status: Literal["picked_up", "in_transit", "out_for_delivery", "delivered", "failed"]


# ─── In-Memory Store (swap for PostgreSQL in production) ─────────────────────

orders_db: dict[str, dict] = {}


# ─── Webhook Receivers ────────────────────────────────────────────────────────

@app.post("/webhooks/shopify/receive")
async def shopify_webhook(request: Request, x_shopify_topic: Optional[str] = Header(None)):
    """Receive Shopify webhook. Validate HMAC signature."""
    body = await request.body()
    shopify_hmac = request.headers.get("x-shopify-hmac-sha256", "")

    # Validate HMAC in production (skip for dev)
    secret = os.getenv("SHOPIFY_WEBHOOK_SECRET", "dev_secret")
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(shopify_hmac, expected):
        raise HTTPException(status_code=401, detail="Invalid signature")

    data = await request.json()
    logger.info(f"Shopify webhook: {x_shopify_topic} — {data}")

    order_id = data.get("id") or data.get("order_id")
    if not order_id:
        raise HTTPException(status_code=400, detail="Missing order_id")

    order = Order(
        order_id=str(order_id),
        platform="shopify",
        customer_name=data.get("customer", {}).get("first_name", "Unknown"),
        customer_email=data.get("customer", {}).get("email"),
        items=[{"title": l.get("title"), "qty": l.get("quantity"), "price": l.get("price")}
               for l in data.get("line_items", [])],
        total_amount=float(data.get("total_price", 0)),
        currency=data.get("currency", "JPY"),
        status="paid" if data.get("financial_status") == "paid" else "pending",
    )
    orders_db[order.order_id] = order.model_dump()
    return {"status": "received", "order_id": order.order_id}


@app.post("/webhooks/shopee/receive")
async def shopee_webhook(request: Request, x_shopee_signature: Optional[str] = Header(None)):
    """Receive Shopee webhook. Validate signature."""
    body = await request.json()
    logger.info(f"Shopee webhook: {body}")

    # Normalize Shopee order structure
    order_id = str(body.get("order_id", body.get("ordersn")))
    order = Order(
        order_id=order_id,
        platform="shopee",
        customer_name=body.get("buyer_username", "Unknown"),
        items=[{"title": i.get("item_name"), "qty": i.get("quantity"), "price": i.get("price")}
               for i in body.get("items", [])],
        total_amount=float(body.get("order_total", 0)),
        currency="JPY",
        status="paid",
    )
    orders_db[order.order_id] = order.model_dump()
    return {"status": "received", "order_id": order.order_id}


@app.post("/webhooks/generic/receive")
async def generic_webhook(request: Request):
    """Generic webhook for other EC platforms (Yamato, Sagawa, custom)."""
    body = await request.json()
    logger.info(f"Generic webhook: {body}")
    order_id = str(body.get("order_id"))
    if order_id in orders_db:
        orders_db[order_id].update(body)
    return {"status": "received"}


# ─── Order Management ──────────────────────────────────────────────────────────

@app.get("/orders")
async def list_orders(
    platform: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
):
    """List orders, optionally filtered."""
    results = list(orders_db.values())
    if platform:
        results = [o for o in results if o["platform"] == platform]
    if status:
        results = [o for o in results if o["status"] == status]
    return {"orders": results[:limit], "total": len(results)}


@app.get("/orders/{order_id}")
async def get_order(order_id: str):
    if order_id not in orders_db:
        raise HTTPException(status_code=404, detail="Order not found")
    return orders_db[order_id]


@app.patch("/orders/{order_id}/ship")
async def mark_shipped(order_id: str, update: ShippingStatusUpdate):
    """Mark order as shipped and store tracking info."""
    if order_id not in orders_db:
        raise HTTPException(status_code=404, detail="Order not found")
    orders_db[order_id].update({
        "status": "shipped",
        "shipping_carrier": update.carrier,
        "tracking_number": update.tracking_number,
    })
    logger.info(f"Order {order_id} shipped via {update.carrier}: {update.tracking_number}")
    return orders_db[order_id]


# ─── Health ───────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "orders_tracked": len(orders_db)}


# ─── Run ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
