-- Also brings a database from before versions were counted up to date, hence the IF NOT EXISTS.
CREATE TABLE IF NOT EXISTS tenants (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  key_hash bytea NOT NULL UNIQUE
);

-- Objects a client may be writing right now. One that is never registered is garbage later.
CREATE TABLE IF NOT EXISTS uploads (
  object text PRIMARY KEY,
  tenant bigint NOT NULL REFERENCES tenants,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- The object's name is new for every upload: removing an old pack can never remove a new one
-- that holds the same bytes.
CREATE TABLE IF NOT EXISTS packs (
  tenant bigint NOT NULL REFERENCES tenants,
  id bytea NOT NULL,
  object text NOT NULL UNIQUE,
  size bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant, id)
);

-- Known per tenant only: whether a chunk is stored must not tell one tenant about another.
CREATE TABLE IF NOT EXISTS chunks (
  tenant bigint NOT NULL,
  id bytea NOT NULL,
  pack bytea NOT NULL,
  frame_start integer NOT NULL,
  frame_length integer NOT NULL,
  chunk_offset integer NOT NULL,
  size integer NOT NULL,
  PRIMARY KEY (tenant, id),
  FOREIGN KEY (tenant, pack) REFERENCES packs ON DELETE CASCADE
);
-- For removing a pack's chunks with it. Without the tenant, so that looking a chunk up by tenant and
-- id has only the primary key to use: with old statistics Postgres took an index on (tenant, pack)
-- and read every chunk of the tenant for each id.
DROP INDEX IF EXISTS chunks_by_pack;
CREATE INDEX IF NOT EXISTS chunks_in_pack ON chunks (pack);

CREATE TABLE IF NOT EXISTS snapshots (
  tenant bigint NOT NULL REFERENCES tenants,
  id text NOT NULL,
  workspace text NOT NULL,
  object text NOT NULL UNIQUE,
  files integer NOT NULL,
  bytes bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant, id)
);
-- Where a snapshot came from, what was said about it, and the hash of its tree.
ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS parent text NOT NULL DEFAULT '';
ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS note text NOT NULL DEFAULT '';
ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS tree bytea NOT NULL DEFAULT ''::bytea;
CREATE INDEX IF NOT EXISTS snapshots_by_workspace ON snapshots (tenant, workspace, created_at DESC);

-- Without ON DELETE, this key is what stops a pack from being removed under a new snapshot.
CREATE TABLE IF NOT EXISTS snapshot_packs (
  tenant bigint NOT NULL,
  snapshot text NOT NULL,
  pack bytea NOT NULL,
  PRIMARY KEY (tenant, snapshot, pack),
  FOREIGN KEY (tenant, snapshot) REFERENCES snapshots ON DELETE CASCADE,
  FOREIGN KEY (tenant, pack) REFERENCES packs
);
CREATE INDEX IF NOT EXISTS snapshot_packs_by_pack ON snapshot_packs (tenant, pack);

-- What a tenant may store (NULL: the server's default, 0: no limit), and the bytes that count
-- towards it: packs, uploads that may still arrive, and manifests.
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS quota_bytes bigint;
ALTER TABLE uploads ADD COLUMN IF NOT EXISTS size bigint NOT NULL DEFAULT 0;
ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS stored bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS uploads_by_tenant ON uploads (tenant);

CREATE TABLE IF NOT EXISTS garbage (object text PRIMARY KEY);

-- How often each tenant has asked lately, counted here so that all service processes share it: the
-- time at which the tenant would again have its whole burst. Losing it in a crash costs nothing.
CREATE UNLOGGED TABLE IF NOT EXISTS buckets (tenant bigint PRIMARY KEY, full_at timestamptz NOT NULL);
