import os

import razorpay
from fastapi import FastAPI, HTTPException

from .models import Cart, Order, Payment

app = FastAPI(title="shop")

client = razorpay.Client(
    auth=(os.environ["RAZORPAY_KEY_ID"], os.environ["RAZORPAY_KEY_SECRET"])
)


@app.get("/products")
def list_products():
    return {"products": []}


@app.get("/cart")
def get_cart():
    return {"items": []}


@app.post("/cart/items")
def add_to_cart(sku: str, qty: int = 1):
    return {"sku": sku, "qty": qty}


@app.post("/checkout")
def checkout(cart_id: str):
    """Create a Razorpay order and hand the client a payment intent."""
    order = client.order.create({"amount": 10000, "currency": "INR"})
    return {"razorpay_order_id": order["id"]}


@app.post("/payments/webhook")
def payment_webhook(payload: dict):
    if payload.get("event") != "payment.captured":
        raise HTTPException(400, "unexpected event")
    return {"ok": True}


@app.get("/orders")
def list_orders():
    return {"orders": []}


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    return {"id": order_id}


@app.post("/refunds")
def refund(payment_id: str, amount: int):
    return client.payment.refund(payment_id, {"amount": amount})
