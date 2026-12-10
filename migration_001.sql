-- =====================================================================
-- Migration 001: Data-integrity rules for ai_job_recommendation
-- Target:   MySQL 8.0.46
-- Status:   FOR REVIEW. Not executed.
--
-- Decisions applied:
--   1. jobs.agent_id stays OPTIONAL (NULL); its foreign key is untouched.
--   2. Agent names are UNIQUE per platform: UNIQUE (agent_name, platform).
--   3. agent_activity_logs keeps agent_name / model_name / platform
--      as historical snapshots (documented with column comments).
--
-- Safety:
--   - No DROP COLUMN, DROP TABLE, DELETE, TRUNCATE or UPDATE.
--   - No column is made shorter; no foreign key column is modified.
--   - Each ALTER is all-or-nothing, but ALTERs cannot be ROLLED BACK,
--     so take the backup in STEP 0 first.
--
-- Formatting:
--   - Every line is kept short so editors and terminals do not wrap
--     keywords or strings. No string literal spans more than one line.
-- =====================================================================


-- ---------------------------------------------------------------------
-- STEP 0: BACKUP (run in a terminal, NOT inside MySQL)
--
-- Windows PowerShell (each line ends with a backtick ` ):
--
--   mysqldump --host=<host> --user=<user> -p `
--     --single-transaction --routines --triggers `
--     --default-character-set=utf8mb4 `
--     --result-file=backup_before_001.sql `
--     ai_job_recommendation
--
-- Git Bash / Linux / macOS (each line ends with a backslash \ ):
--
--   mysqldump --host=<host> --user=<user> -p \
--     --single-transaction --routines --triggers \
--     --default-character-set=utf8mb4 \
--     --result-file=backup_before_001.sql \
--     ai_job_recommendation
--
-- Use --result-file instead of "> file": in Windows PowerShell 5.1,
-- ">" writes UTF-16, which produces a backup MySQL cannot restore.
-- -p with no value makes mysqldump ask for the password securely.
-- Check that backup_before_001.sql exists and is not empty.
-- ---------------------------------------------------------------------

USE ai_job_recommendation;


-- ---------------------------------------------------------------------
-- STEP 1: Session safety settings (affect only this connection)
--   strict mode -> MySQL errors out instead of silently changing data
--   UTC         -> TIMESTAMP -> DATETIME conversion does not shift times
-- The mode list is built with CONCAT_WS so each mode sits on its own
-- line and no mode name can be split by line wrapping.
-- ---------------------------------------------------------------------
SET SESSION sql_mode = CONCAT_WS(',',
  'ONLY_FULL_GROUP_BY',
  'STRICT_TRANS_TABLES',
  'NO_ZERO_IN_DATE',
  'NO_ZERO_DATE',
  'ERROR_FOR_DIVISION_BY_ZERO',
  'NO_ENGINE_SUBSTITUTION'
);

SET SESSION time_zone = '+00:00';

-- Confirm both settings took effect (READ-ONLY)
SELECT @@SESSION.sql_mode AS sql_mode, @@SESSION.time_zone AS time_zone;


-- ---------------------------------------------------------------------
-- STEP 2: Pre-flight checks (READ-ONLY)
--   Write down the row counts, then check that EVERY problem count
--   is 0. If any problem count is not 0, STOP and clean that data.
-- ---------------------------------------------------------------------

-- 2a. Row counts BEFORE the migration (compare again in STEP 7)
SELECT
  (SELECT COUNT(*) FROM ai_agents)           AS ai_agents,
  (SELECT COUNT(*) FROM jobs)                AS jobs,
  (SELECT COUNT(*) FROM search_logs)         AS search_logs,
  (SELECT COUNT(*) FROM agent_activity_logs) AS agent_activity_logs;

-- 2b. Problem counts (all must be 0)
SELECT
  (SELECT COUNT(*) FROM ai_agents
     WHERE model_name IS NULL
        OR platform IS NULL)
    AS agents_missing_required,
  (SELECT COUNT(*) FROM ai_agents
     WHERE TRIM(agent_name) = ''
        OR TRIM(platform) = '')
    AS agents_blank_values,
  (SELECT COUNT(*) FROM (
     SELECT 1 FROM ai_agents
     GROUP BY agent_name, platform
     HAVING COUNT(*) > 1) d)
    AS agents_duplicate_name_platform,
  (SELECT COUNT(*) FROM jobs
     WHERE job_role IS NULL
        OR company_name IS NULL
        OR apply_url IS NULL)
    AS jobs_missing_required,
  (SELECT COUNT(*) FROM jobs
     WHERE TRIM(job_role) = ''
        OR TRIM(company_name) = '')
    AS jobs_blank_values,
  (SELECT COUNT(*) FROM (
     SELECT 1 FROM jobs
     WHERE apply_url IS NOT NULL
     GROUP BY apply_url
     HAVING COUNT(*) > 1) d)
    AS jobs_duplicate_apply_url,
  (SELECT COUNT(*) FROM jobs
     WHERE experience_start < 0
        OR experience_end < experience_start)
    AS jobs_bad_experience,
  (SELECT COUNT(*) FROM jobs
     WHERE apply_url NOT LIKE 'http://%'
       AND apply_url NOT LIKE 'https://%')
    AS jobs_bad_url,
  (SELECT COUNT(*) FROM search_logs
     WHERE search_query IS NULL
        OR platform IS NULL
        OR status IS NULL
        OR jobs_found IS NULL)
    AS search_missing_required,
  (SELECT COUNT(*) FROM search_logs
     WHERE jobs_found < 0
        OR search_time < 0
        OR TRIM(search_query) = ''
        OR (status = 'Failed' AND jobs_found <> 0))
    AS search_bad_values,
  (SELECT COUNT(*) FROM agent_activity_logs
     WHERE execution_status IS NULL
        OR start_time IS NULL)
    AS activity_missing_required,
  (SELECT COUNT(*) FROM agent_activity_logs
     WHERE end_time < start_time
        OR (execution_status = 'Running' AND end_time IS NOT NULL))
    AS activity_bad_values,
  (SELECT COUNT(*) FROM jobs
     WHERE created_at IS NULL OR updated_at IS NULL)
  + (SELECT COUNT(*) FROM search_logs
     WHERE created_at IS NULL)
  + (SELECT COUNT(*) FROM agent_activity_logs
     WHERE created_at IS NULL)
    AS missing_timestamps;

-- 2c. Confirm every text column's "Collation" is utf8mb4_0900_ai_ci.
--     MODIFY applies the table default, so a column with a different
--     collation would be silently changed. If one differs, STOP.
SHOW FULL COLUMNS FROM ai_agents;
SHOW FULL COLUMNS FROM jobs;
SHOW FULL COLUMNS FROM search_logs;
SHOW FULL COLUMNS FROM agent_activity_logs;


-- =====================================================================
-- STEP 3: ai_agents (parent table: done first)
-- =====================================================================

-- [A1] Required fields + bookkeeping columns
ALTER TABLE ai_agents
  MODIFY COLUMN model_name VARCHAR(100) NOT NULL,
  MODIFY COLUMN platform   VARCHAR(100) NOT NULL,
  ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1
    COMMENT '1 = in use, 0 = retired (retire instead of delete)',
  ADD COLUMN created_at DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP,
  ADD COLUMN updated_at DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP
    ON UPDATE CURRENT_TIMESTAMP;

-- [A2] Unique agent name per platform + no blank values
ALTER TABLE ai_agents
  ADD CONSTRAINT uq_ai_agents_name_platform
    UNIQUE (agent_name, platform),
  ADD CONSTRAINT chk_ai_agents_name_not_blank
    CHECK (TRIM(agent_name) <> ''),
  ADD CONSTRAINT chk_ai_agents_platform_not_blank
    CHECK (TRIM(platform) <> '');


-- =====================================================================
-- STEP 4: jobs
--   agent_id and foreign key jobs_ibfk_1 are NOT touched
--   (agent_id stays optional / NULL-able).
-- =====================================================================

-- [J1] Required fields, extra employment types, DATETIME timestamps
ALTER TABLE jobs
  MODIFY COLUMN job_role     VARCHAR(150) NOT NULL,
  MODIFY COLUMN company_name VARCHAR(150) NOT NULL,
  MODIFY COLUMN apply_url    TEXT NOT NULL,
  MODIFY COLUMN emp_type
    ENUM('Internship', 'Full-time', 'Part-time', 'Contract') NULL,
  MODIFY COLUMN created_at DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP,
  MODIFY COLUMN updated_at DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP
    ON UPDATE CURRENT_TIMESTAMP;

-- [J2] Duplicate-job guard: auto-computed fingerprint of apply_url
ALTER TABLE jobs
  ADD COLUMN apply_url_hash BINARY(32)
    AS (UNHEX(SHA2(apply_url, 256))) STORED
    COMMENT 'SHA-256 of apply_url for uniqueness. Never write to it.',
  ADD CONSTRAINT uq_jobs_apply_url
    UNIQUE (apply_url_hash);

-- [J3] Value rules
ALTER TABLE jobs
  ADD CONSTRAINT chk_jobs_exp_start
    CHECK (experience_start >= 0),
  ADD CONSTRAINT chk_jobs_exp_range
    CHECK (experience_end >= experience_start),
  ADD CONSTRAINT chk_jobs_apply_url
    CHECK (apply_url LIKE 'http://%' OR apply_url LIKE 'https://%'),
  ADD CONSTRAINT chk_jobs_role_not_blank
    CHECK (TRIM(job_role) <> ''),
  ADD CONSTRAINT chk_jobs_company_not_blank
    CHECK (TRIM(company_name) <> '');

-- [J4] Faster "newest jobs first"
ALTER TABLE jobs
  ADD INDEX idx_jobs_posted_on (posted_on);


-- =====================================================================
-- STEP 5: search_logs
--   agent_id and foreign key search_logs_ibfk_1 are NOT touched.
-- =====================================================================

-- [S1] Required fields, documented units, DATETIME timestamp
ALTER TABLE search_logs
  MODIFY COLUMN search_query VARCHAR(255) NOT NULL,
  MODIFY COLUMN platform     VARCHAR(100) NOT NULL,
  MODIFY COLUMN jobs_found   INT NOT NULL DEFAULT 0,
  MODIFY COLUMN search_time  DECIMAL(10,2) NULL
    COMMENT 'Duration of the search, in seconds',
  MODIFY COLUMN status ENUM('Success', 'Failed') NOT NULL,
  MODIFY COLUMN created_at DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP;

-- [S2] Value rules
ALTER TABLE search_logs
  ADD CONSTRAINT chk_search_jobs_found
    CHECK (jobs_found >= 0),
  ADD CONSTRAINT chk_search_time
    CHECK (search_time >= 0),
  ADD CONSTRAINT chk_search_failed_zero
    CHECK (status = 'Success' OR jobs_found = 0),
  ADD CONSTRAINT chk_search_query_not_blank
    CHECK (TRIM(search_query) <> '');

-- [S3] Faster "this agent's recent searches"
--      (the existing agent_id index is KEPT)
ALTER TABLE search_logs
  ADD INDEX idx_search_agent_time (agent_id, created_at);


-- =====================================================================
-- STEP 6: agent_activity_logs
--   Snapshot columns are KEPT. agent_id and foreign key
--   agent_activity_logs_ibfk_1 are NOT touched.
-- =====================================================================

-- [L1] Document snapshot columns (type and nullability unchanged),
--      required fields, DATETIME timestamp
ALTER TABLE agent_activity_logs
  MODIFY COLUMN agent_name VARCHAR(100) NULL
    COMMENT 'Snapshot of ai_agents.agent_name at run time',
  MODIFY COLUMN model_name VARCHAR(100) NULL
    COMMENT 'Snapshot of ai_agents.model_name at run time',
  MODIFY COLUMN platform VARCHAR(100) NULL
    COMMENT 'Snapshot of ai_agents.platform at run time',
  MODIFY COLUMN execution_status
    ENUM('Success', 'Failed', 'Running') NOT NULL DEFAULT 'Running',
  MODIFY COLUMN start_time DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP,
  MODIFY COLUMN created_at DATETIME NOT NULL
    DEFAULT CURRENT_TIMESTAMP;

-- [L2] Value rules
ALTER TABLE agent_activity_logs
  ADD CONSTRAINT chk_activity_time_order
    CHECK (end_time >= start_time),
  ADD CONSTRAINT chk_activity_running_no_end
    CHECK (execution_status <> 'Running' OR end_time IS NULL);

-- [L3] OPTIONAL stricter rules.
--      To enable, remove the leading "-- " from all five lines below.
-- ALTER TABLE agent_activity_logs
--   ADD CONSTRAINT chk_activity_finished_has_end
--     CHECK (execution_status = 'Running' OR end_time IS NOT NULL),
--   ADD CONSTRAINT chk_activity_failed_has_error
--     CHECK (execution_status <> 'Failed' OR error_message IS NOT NULL);


-- =====================================================================
-- STEP 7: Verify (READ-ONLY)
-- =====================================================================
SHOW CREATE TABLE ai_agents;
SHOW CREATE TABLE jobs;
SHOW CREATE TABLE search_logs;
SHOW CREATE TABLE agent_activity_logs;

-- Row counts must EQUAL the counts from STEP 2a (no rows were lost)
SELECT
  (SELECT COUNT(*) FROM ai_agents)           AS ai_agents,
  (SELECT COUNT(*) FROM jobs)                AS jobs,
  (SELECT COUNT(*) FROM search_logs)         AS search_logs,
  (SELECT COUNT(*) FROM agent_activity_logs) AS agent_activity_logs;


-- =====================================================================
-- OPTIONAL, NOT PART OF THIS MIGRATION:
-- Keep jobs when their agent is deleted (agent_id becomes NULL).
-- Dropping and re-adding a foreign key changes only the rule;
-- no rows are deleted.
-- =====================================================================
-- ALTER TABLE jobs DROP FOREIGN KEY jobs_ibfk_1;
-- ALTER TABLE jobs
--   ADD CONSTRAINT fk_jobs_agent
--     FOREIGN KEY (agent_id) REFERENCES ai_agents (agent_id)
--     ON DELETE SET NULL
--     ON UPDATE NO ACTION;

-- ======================= END OF MIGRATION 001 ========================
