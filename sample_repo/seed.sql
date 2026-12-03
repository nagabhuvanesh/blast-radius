CREATE TABLE orders (id INTEGER PRIMARY KEY, total REAL NOT NULL, status TEXT NOT NULL);
INSERT INTO orders (id, total, status) VALUES (1, 9.5, 'paid'), (2, 20.0, 'open'), (3, 4.25, 'paid');
