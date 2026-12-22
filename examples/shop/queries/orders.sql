-- name: orders_of_customer
-- param: customer = 1
SELECT id, placed_on, total_cents
FROM orders
WHERE customer_id = :customer
ORDER BY placed_on DESC;

-- name: open_orders_by_city
-- param: city = "Oslo"
SELECT o.id, c.email
FROM orders AS o
JOIN customers AS c ON c.id = o.customer_id
WHERE o.status = 'open' AND c.city = :city;

-- name: customer_by_email
-- param: email = "one@example.test"
SELECT id FROM customers WHERE email = :email;
