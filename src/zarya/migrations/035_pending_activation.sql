-- 034 changes existing settings. Only the admitted application may apply it.
CREATE TABLE pending_activation (
    version TEXT PRIMARY KEY NOT NULL CHECK (version = '034_group_initiative.sql')
);
INSERT INTO pending_activation(version)
SELECT '034_group_initiative.sql'
WHERE NOT EXISTS (
    SELECT 1 FROM schema_migrations WHERE version = '034_group_initiative.sql'
);
