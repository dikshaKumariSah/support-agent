-- Sample data for ElectroMart (made-up). Run after schema.sql.
-- Tickets are not included: Dhriti creates them during chats.

INSERT INTO customers (id, name, phone, email, address, city, state, pincode) VALUES (1, 'Asha Rao', '9800000001', 'asha@example.com', '12 MG Road', 'Bengaluru', 'Karnataka', '560001');
INSERT INTO customers (id, name, phone, email, address, city, state, pincode) VALUES (2, 'Ravi Rao', '9800000001', 'ravi@example.com', '12 MG Road', 'Bengaluru', 'Karnataka', '560001');

INSERT INTO stores (id, name, address, city, pincode, has_repair_staff, opens_at, closes_at) VALUES (1, 'ElectroMart MG Road', '45 MG Road', 'Bengaluru', '560001', TRUE, '10:00', '19:00');
INSERT INTO stores (id, name, address, city, pincode, has_repair_staff, opens_at, closes_at) VALUES (2, 'ElectroMart Indiranagar', '12 100 Feet Road, Indiranagar', 'Bengaluru', '560038', TRUE, '10:00', '19:00');
INSERT INTO stores (id, name, address, city, pincode, has_repair_staff, opens_at, closes_at) VALUES (3, 'ElectroMart Jayanagar', '8 11th Main Road, Jayanagar', 'Bengaluru', '560041', FALSE, '10:00', '19:00');
INSERT INTO stores (id, name, address, city, pincode, has_repair_staff, opens_at, closes_at) VALUES (4, 'ElectroMart Whitefield', '3 ITPL Main Road, Whitefield', 'Bengaluru', '560066', TRUE, '10:00', '19:00');

INSERT INTO memberships (id, customer_id, tier, start_date, last_payment_date, last_payment_amount, renewal_date, status, cancel_reason) VALUES (1, 1, 'Silver', '2026-01-10', '2026-01-10', 1999.00, '2027-01-10', 'Active', NULL);
INSERT INTO memberships (id, customer_id, tier, start_date, last_payment_date, last_payment_amount, renewal_date, status, cancel_reason) VALUES (2, 2, 'Gold', '2026-03-01', '2026-03-01', 13999.00, '2027-03-01', 'Active', NULL);

INSERT INTO orders (id, customer_id, product, order_date, warranty_months, expected_delivery, status, courier_status, delay_reason, amount, category) VALUES (1, 1, 'Laptop', '2026-11-05', 12, '2026-11-10', 'On the way', 'Held at facility', 'Heavy rain in the area', 54999.00, 'Device');
INSERT INTO orders (id, customer_id, product, order_date, warranty_months, expected_delivery, status, courier_status, delay_reason, amount, category) VALUES (2, 2, 'Washing machine', '2026-06-15', 24, '2026-06-20', 'Delivered', 'Delivered', NULL, 32999.00, 'Large appliance');
INSERT INTO orders (id, customer_id, product, order_date, warranty_months, expected_delivery, status, courier_status, delay_reason, amount, category) VALUES (3, 1, 'Headphones', '2024-08-10', 12, '2024-08-14', 'Delivered', 'Delivered', NULL, 2999.00, 'Device');
INSERT INTO orders (id, customer_id, product, order_date, warranty_months, expected_delivery, status, courier_status, delay_reason, amount, category) VALUES (4, 2, 'Phone', '2026-09-20', 12, '2026-09-24', 'Delivered', 'Delivered', NULL, 24999.00, 'Device');

INSERT INTO services (id, customer_id, order_id, type, location, appointment_time, status, store_id, problem_description) VALUES (1, 1, 1, 'Laptop repair', 'Store', '2026-11-20 14:30:00', 'Booked', 1, 'Screen flickers when the lid is moved');

INSERT INTO plans (id, customer_id, order_id, type, source, start_date, end_date, price) VALUES (2, 1, 1, 'Antivirus subscription', 'Separate', '2026-11-05', '2027-11-05', 999.00);
INSERT INTO plans (id, customer_id, order_id, type, source, start_date, end_date, price) VALUES (3, 1, 1, 'Protection plan', 'Separate', '2026-11-05', '2028-11-05', 3999.00);

-- Move each id counter past the rows above, so new rows don't reuse an id.
SELECT setval(pg_get_serial_sequence('customers', 'id'), (SELECT MAX(id) FROM customers));
SELECT setval(pg_get_serial_sequence('stores', 'id'), (SELECT MAX(id) FROM stores));
SELECT setval(pg_get_serial_sequence('memberships', 'id'), (SELECT MAX(id) FROM memberships));
SELECT setval(pg_get_serial_sequence('orders', 'id'), (SELECT MAX(id) FROM orders));
SELECT setval(pg_get_serial_sequence('services', 'id'), (SELECT MAX(id) FROM services));
SELECT setval(pg_get_serial_sequence('plans', 'id'), (SELECT MAX(id) FROM plans));
