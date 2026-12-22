-- Rights for the database role TigerFS mounts with (KB_MOUNT_DATABASE_URL).
--
-- TigerFS shows every table its role can SEE as a directory at the mount
-- root, where plain file writes edit, delete and DROP it. So the mount gets a
-- role that can see the wiki and nothing else, and the app's own pool keeps
-- the role that owns kb_chunks, the session tables and the rest.
--
-- Run as the role that owns the KB database, AFTER the app has started at
-- least once (the `memory` workspace must already exist), and after creating
-- the role yourself, with plain SQL so it inherits nothing:
--
--     CREATE ROLE kb_mount LOGIN PASSWORD '...';
--
-- The password is not in this file on purpose. A role made through a hosting
-- console may be granted a broad default membership; check with
--     SELECT rolname FROM pg_roles WHERE pg_has_role('kb_mount', oid, 'member');
-- which should list kb_mount and nothing else.
--
-- Exactly these five grants were measured to serve the wiki - read, write,
-- overwrite, mkdir, rename, delete - on TigerFS 0.7.0, while hiding every
-- other table and refusing DROP and workspace creation. A workspace is a
-- table in the `tigerfs` schema presented through a view of the same name in
-- `public`, which is why one grant names `public.memory`.
-- tests/test_mount_role.py runs this file. Idempotent.

GRANT USAGE ON SCHEMA tigerfs TO kb_mount;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA tigerfs TO kb_mount;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.memory TO kb_mount;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA tigerfs TO kb_mount;
GRANT USAGE ON SCHEMA public TO kb_mount;
