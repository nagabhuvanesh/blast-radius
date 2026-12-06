-- Hand-written edge rows, added after the generated rows.
-- A NULL total, tied totals, and totals that sort differently as text (10.0 and 100.0 before 9.5).
INSERT INTO orders (id, user_id, total, status) VALUES
  (9001, 1, NULL, 'open'),
  (9002, 2, 9.5, 'paid'),
  (9003, 3, 9.5, 'paid'),
  (9004, 1, 10.0, 'paid'),
  (9005, 2, 100.0, 'paid');
