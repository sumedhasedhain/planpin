CREATE TABLE customers (
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  city TEXT NOT NULL
);

CREATE TABLE orders (
  id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers (id),
  status TEXT NOT NULL,
  placed_on TEXT NOT NULL,
  total_cents INTEGER NOT NULL
);

CREATE INDEX idx_orders_customer ON orders (customer_id, placed_on);
CREATE INDEX idx_orders_status ON orders (status);
