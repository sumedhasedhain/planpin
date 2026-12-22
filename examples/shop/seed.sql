-- Synthetic data.
INSERT INTO customers (id, email, city) VALUES
  (1, 'one@example.test', 'Oslo'),
  (2, 'two@example.test', 'Kathmandu');
INSERT INTO orders (customer_id, status, placed_on, total_cents) VALUES
  (1, 'open', '2026-01-04', 1250),
  (1, 'paid', '2026-02-11', 4800),
  (2, 'paid', '2026-02-12', 990);
