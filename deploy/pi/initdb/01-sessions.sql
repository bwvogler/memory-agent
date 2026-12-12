-- Runs once, when the pgdata volume is first initialised.
--
-- `kb` is created by POSTGRES_DB and holds the wiki (TigerFS's tables and
-- kb_chunks). Transcripts and conversations get their own database, so the two
-- dumps a hosted Postgres gives you restore here name for name - see
-- docs/pi-cutover.md.
CREATE DATABASE sessions;
