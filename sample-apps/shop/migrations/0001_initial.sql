CREATE TABLE carts (id SERIAL PRIMARY KEY, customer_id INTEGER NOT NULL);
CREATE TABLE orders (
  id SERIAL PRIMARY KEY,
  cart_id INTEGER REFERENCES carts(id),
  total_inr NUMERIC(10,2) NOT NULL,
  status VARCHAR(32) DEFAULT 'pending'
);
CREATE TABLE payments (
  id SERIAL PRIMARY KEY,
  order_id INTEGER REFERENCES orders(id),
  razorpay_payment_id VARCHAR(64) UNIQUE,
  amount_inr NUMERIC(10,2) NOT NULL
);
