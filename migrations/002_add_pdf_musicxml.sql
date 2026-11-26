-- Adds MusicXML tracking to pdf_detail, for the PDF -> MusicXML converter
-- (tools/musicxml-converter) and, later, transposition.
--
--   musicxml_r2_key      R2 object key of the .mxl file; NULL until converted
--   musicxml_status      NULL = not attempted yet, 'done', or 'failed'
--   musicxml_error       why the last attempt failed, so it can be reviewed
--   musicxml_updated_at  unix seconds of the last attempt, success or failure
--
-- The status exists because optical music recognition does fail on some
-- scans. Without it a failed PDF looks exactly like an untried one, and the
-- converter would retry it on every run. Failed rows are skipped unless the
-- converter is run with --retry-failed.
--
-- schema.sql declares these too, for fresh installs. Its CREATE TABLE is
-- IF NOT EXISTS, so this file is the path for an existing database.
--
-- Run once. A second run fails with "duplicate column name", which means it is
-- already applied.

ALTER TABLE pdf_detail ADD COLUMN musicxml_r2_key TEXT;
ALTER TABLE pdf_detail ADD COLUMN musicxml_status TEXT CHECK (musicxml_status IN ('done', 'failed'));
ALTER TABLE pdf_detail ADD COLUMN musicxml_error TEXT;
ALTER TABLE pdf_detail ADD COLUMN musicxml_updated_at INTEGER;
