-- Who may write a workspace, for as long as it says so again in time. The token goes up with each
-- new holder, so that a commit of an earlier one is told apart however late it arrives.
CREATE TABLE leases (
  tenant bigint NOT NULL REFERENCES tenants,
  workspace text NOT NULL,
  holder text NOT NULL,
  token bigint NOT NULL,
  expires_at timestamptz NOT NULL,
  PRIMARY KEY (tenant, workspace)
);
