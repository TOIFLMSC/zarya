CREATE TABLE research_reply_dependencies (
 research_id INTEGER NOT NULL REFERENCES research_runs(id) ON DELETE CASCADE,
 source_id INTEGER NOT NULL REFERENCES research_runs(id) ON DELETE CASCADE,
 PRIMARY KEY(research_id,source_id),
 CHECK(source_id < research_id)
);
CREATE INDEX research_reply_dependency_source
 ON research_reply_dependencies(source_id,research_id);
