-- Most of a manifest is the one before it, so it may be stored as what differs from a whole one:
-- `base` names that object.
ALTER TABLE snapshots ADD COLUMN base text NOT NULL DEFAULT '';
CREATE INDEX snapshots_by_base ON snapshots (base) WHERE base <> '';

-- Whole manifests whose own snapshot is gone, kept while others are told as differences from them.
CREATE TABLE keyframes (
  object text PRIMARY KEY,
  tenant bigint NOT NULL REFERENCES tenants,
  stored bigint NOT NULL
);
CREATE INDEX keyframes_by_tenant ON keyframes (tenant);

-- A snapshot that retention is to leave alone.
ALTER TABLE snapshots ADD COLUMN pinned boolean NOT NULL DEFAULT false;
