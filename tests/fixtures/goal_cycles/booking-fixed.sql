CREATE TABLE reservations (slot TEXT NOT NULL, active INTEGER NOT NULL);
CREATE UNIQUE INDEX one_booking ON reservations(slot) WHERE active = 1;
