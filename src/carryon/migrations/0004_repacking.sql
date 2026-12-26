-- An object whose chunks were moved elsewhere is still read by whoever asked where they were
-- before the move, so it is removed only later.
ALTER TABLE garbage ADD COLUMN not_before timestamptz NOT NULL DEFAULT now();
