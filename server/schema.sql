-- Prefixed, as the database is breezy's too, which has a table named records
CREATE TABLE cclogged_accounts (
  name VARCHAR(64) NOT NULL PRIMARY KEY,
  version BIGINT NOT NULL
);

CREATE TABLE cclogged_records (
  account VARCHAR(64) NOT NULL,
  version BIGINT NOT NULL,
  source VARCHAR(64) NOT NULL,
  hash BINARY(32) NOT NULL,
  ts BIGINT NOT NULL,
  kind VARCHAR(8) NOT NULL,
  line VARBINARY(4096) NOT NULL,
  PRIMARY KEY (account, version),
  UNIQUE (account, hash)
);
