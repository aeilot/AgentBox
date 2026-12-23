CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    cpu INTEGER NOT NULL CHECK(cpu>0),
    memory_mib INTEGER NOT NULL CHECK(memory_mib>0),
    resource_policy TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','deleting','deleted')),
    cpu_us INTEGER NOT NULL DEFAULT 0,
    peak_bytes INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 1,
    created_ms INTEGER NOT NULL
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS group_names ON groups(owner, name) WHERE state <> 'deleted';
CREATE TABLE IF NOT EXISTS artifacts (
    gid TEXT NOT NULL REFERENCES groups(id),
    name TEXT NOT NULL,
    body BLOB NOT NULL,
    PRIMARY KEY(gid, name)
) STRICT;
-- One host-wide payload counter. A legacy ledger is seeded under the same
-- write transaction that installs the triggers. Deletes include Group teardown.
CREATE TABLE IF NOT EXISTS artifact_usage (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    bytes INTEGER NOT NULL CHECK(bytes>=0)
) STRICT;
INSERT INTO artifact_usage
    SELECT 1, (SELECT coalesce(sum(length(body)),0) FROM artifacts)
    WHERE NOT EXISTS (SELECT 1 FROM artifact_usage);
CREATE TRIGGER IF NOT EXISTS artifact_insert AFTER INSERT ON artifacts BEGIN
    UPDATE artifact_usage SET bytes=bytes+length(NEW.body) WHERE singleton=1;
END;
CREATE TRIGGER IF NOT EXISTS artifact_resize AFTER UPDATE OF body ON artifacts BEGIN
    UPDATE artifact_usage SET bytes=bytes-length(OLD.body)+length(NEW.body) WHERE singleton=1;
END;
CREATE TRIGGER IF NOT EXISTS artifact_delete AFTER DELETE ON artifacts BEGIN
    UPDATE artifact_usage SET bytes=bytes-length(OLD.body) WHERE singleton=1;
END;
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    gid TEXT NOT NULL REFERENCES groups(id),
    name TEXT NOT NULL,
    batch TEXT NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('binding','leased','draining','resetting','reset_verified','destroyed')),
    expires_ms INTEGER NOT NULL DEFAULT 0,
    vcpus INTEGER NOT NULL DEFAULT 1 CHECK(vcpus BETWEEN 1 AND 16),
    closed_ms INTEGER
) STRICT;
CREATE INDEX IF NOT EXISTS by_batch ON agents(gid, batch);
-- Retention is a charged private lease. The public handle changes on each
-- handoff while the shim and accounting retain the original Agent identity.
CREATE TABLE IF NOT EXISTS retained (
    gid TEXT NOT NULL REFERENCES groups(id),
    thread_key TEXT NOT NULL,
    agent TEXT UNIQUE NOT NULL REFERENCES agents(id),
    handle TEXT UNIQUE NOT NULL,
    idle_s INTEGER NOT NULL CHECK(idle_s BETWEEN 1 AND 3600),
    parked_ms INTEGER,
    switching_ms INTEGER,
    PRIMARY KEY(gid, thread_key),
    CHECK(parked_ms IS NULL OR switching_ms IS NULL)
) STRICT;
CREATE TRIGGER IF NOT EXISTS forget_retained AFTER UPDATE OF phase ON agents
WHEN NEW.phase <> 'leased' BEGIN
    DELETE FROM retained WHERE agent=OLD.id;
END;
CREATE UNIQUE INDEX IF NOT EXISTS live_name ON agents(gid,name)
    WHERE phase IN ('binding','leased','draining');
-- Each private shared environment has one physical lease in agents. Logical
-- members reuse a lane only after the shim has fenced its previous serial.
CREATE TABLE IF NOT EXISTS shared_members (
    serial INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    gid TEXT NOT NULL REFERENCES groups(id),
    lease TEXT NOT NULL REFERENCES agents(id),
    credential BLOB NOT NULL CHECK(length(credential)=32),
    name TEXT NOT NULL,
    batch TEXT NOT NULL,
    lane INTEGER NOT NULL CHECK(lane BETWEEN 0 AND 7),
    closing_ms INTEGER,
    closed_ms INTEGER,
    terminal INTEGER NOT NULL DEFAULT 0 CHECK(terminal IN (0,1))
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS live_member ON shared_members(gid,name) WHERE closed_ms IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS live_lane ON shared_members(lease,lane) WHERE closed_ms IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS last_member ON shared_members(lease) WHERE terminal=1;
CREATE INDEX IF NOT EXISTS member_batch ON shared_members(gid,batch);
CREATE INDEX IF NOT EXISTS member_lease ON shared_members(lease);
-- Attribute a physical teardown to exactly one batch, including expiration,
-- forced deletion and recovery. In-flight members wait for actual destruction.
CREATE TRIGGER IF NOT EXISTS draining_members AFTER UPDATE OF phase ON agents
WHEN OLD.phase='leased' AND NEW.phase<>'leased' AND OLD.name=':shared' BEGIN
    UPDATE shared_members SET terminal=1 WHERE serial=(
        SELECT max(serial) FROM shared_members WHERE lease=OLD.id AND closed_ms IS NULL
    );
END;
CREATE TRIGGER IF NOT EXISTS destroyed_members AFTER UPDATE OF phase ON agents
WHEN NEW.phase='destroyed' AND OLD.name=':shared' BEGIN
    UPDATE shared_members SET closed_ms=NEW.closed_ms
        WHERE lease=OLD.id AND closed_ms IS NULL;
END;
-- A durable workspace is optional. A live writer excludes offline import or clone.
-- Each Group has at most one staged image in addition to its published image.
CREATE TABLE IF NOT EXISTS workspaces (
    gid TEXT PRIMARY KEY REFERENCES groups(id),
    version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
    agent TEXT UNIQUE REFERENCES agents(id),
    writer TEXT UNIQUE,
    CHECK ((agent IS NULL) = (writer IS NULL))
) STRICT;
CREATE TABLE IF NOT EXISTS workspace_images (
    id TEXT PRIMARY KEY,
    gid TEXT NOT NULL REFERENCES workspaces(gid) ON DELETE CASCADE,
    staged INTEGER NOT NULL CHECK(staged IN (0,1)),
    bytes INTEGER NOT NULL CHECK(bytes BETWEEN 1 AND 16777216),
    received INTEGER NOT NULL DEFAULT 0 CHECK(received BETWEEN 0 AND bytes),
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    UNIQUE(gid,staged),
    CHECK(staged=1 OR received=bytes)
) STRICT;
CREATE TABLE IF NOT EXISTS workspace_chunks (
    image TEXT NOT NULL REFERENCES workspace_images(id) ON DELETE CASCADE,
    offset INTEGER NOT NULL CHECK(offset>=0),
    body BLOB NOT NULL CHECK(length(body) BETWEEN 1 AND 131072),
    PRIMARY KEY(image,offset)
) STRICT;
CREATE TRIGGER IF NOT EXISTS close_workspace AFTER UPDATE OF phase ON agents
WHEN OLD.phase='leased' AND NEW.phase<>'leased' BEGIN
    DELETE FROM workspace_images WHERE staged=1 AND gid IN (SELECT gid FROM workspaces WHERE agent=OLD.id);
    UPDATE workspaces SET agent=NULL,writer=NULL WHERE agent=OLD.id;
END;
-- One row per physical reservation, retained until teardown is proven. charged_to
-- changes at revoke confirmation. agent remains set until the reset report is final.
CREATE TABLE IF NOT EXISTS slots (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK(state IN ('preparing','ready','binding','leased','draining','resetting','retiring')),
    charged_to TEXT REFERENCES groups(id),
    resource_policy TEXT CHECK(resource_policy IS NULL OR charged_to IS NOT NULL),
    agent TEXT UNIQUE REFERENCES agents(id),
    reusable INTEGER NOT NULL CHECK(reusable IN (0,1)),
    pooled INTEGER NOT NULL CHECK(pooled IN (0,1)),
    generation INTEGER NOT NULL DEFAULT 0,
    proof TEXT,
    cpu_start INTEGER,
    pool_start INTEGER DEFAULT 0,
    final_cpu INTEGER CHECK(final_cpu IS NULL OR (state='retiring' AND final_cpu>=0)),
    reserved_mib INTEGER NOT NULL,
    vcpus INTEGER NOT NULL DEFAULT 1 CHECK(vcpus BETWEEN 1 AND 16),
    policy TEXT NOT NULL,
    changed_ms INTEGER NOT NULL,
    CHECK (charged_to IS NULL OR agent IS NOT NULL),
    CHECK (pooled=1 OR reusable=0),
    CHECK (state NOT IN ('binding','leased','draining') OR charged_to IS NOT NULL),
    CHECK (state NOT IN ('ready','preparing') OR (agent IS NULL AND charged_to IS NULL))
) STRICT;
CREATE INDEX IF NOT EXISTS slots_group ON slots(charged_to);
CREATE TABLE IF NOT EXISTS requests (
    owner TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    admitting INTEGER NOT NULL CHECK (admitting IN (0,1)),
    reply TEXT,
    created_ms INTEGER NOT NULL,
    PRIMARY KEY(owner,scope,key)
) STRICT;
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY,
    ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    details TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS supervisor (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cgroup TEXT NOT NULL,
    boot TEXT NOT NULL
) STRICT;
-- Find the most recent incident even after it leaves the rolling event window.
CREATE INDEX IF NOT EXISTS quarantine_seq ON audit(seq) WHERE kind='quarantine';
CREATE INDEX IF NOT EXISTS missing_meter_seq ON audit(seq)
    WHERE kind IN ('pool_cpu','revoked') AND json_extract(details,'$.cpu_us') IS NULL;
CREATE INDEX IF NOT EXISTS pool_admission_events ON audit(seq)
    WHERE kind IN ('pool_resume_fence','pool_reset_fault');
CREATE INDEX IF NOT EXISTS policy_starts ON audit(seq) WHERE kind='start';
CREATE INDEX IF NOT EXISTS live_agent ON agents(gid, phase, closed_ms);
CREATE INDEX IF NOT EXISTS recent_close ON agents(gid, closed_ms) WHERE closed_ms IS NOT NULL;
CREATE INDEX IF NOT EXISTS pending_admissions ON requests(admitting) WHERE admitting=1 AND reply IS NULL;
CREATE INDEX IF NOT EXISTS unfinished ON agents(gid) WHERE phase NOT IN ('reset_verified','destroyed');
-- Volumes use optimistic publication. The same block in two Groups has
-- independent storage, authorization, billing and deletion lifetimes.
CREATE TABLE IF NOT EXISTS volumes (
    id TEXT PRIMARY KEY,
    gid TEXT NOT NULL REFERENCES groups(id),
    name TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
    sealed INTEGER NOT NULL DEFAULT 0 CHECK(sealed IN (0,1)),
    bytes INTEGER NOT NULL DEFAULT 0 CHECK(bytes BETWEEN 0 AND 16777216),
    sha256 TEXT,
    UNIQUE(gid,id),
    UNIQUE(gid,name),
    CHECK((version=0 AND sha256 IS NULL AND bytes=0 AND sealed=0) OR
          (version>0 AND sha256 IS NOT NULL AND length(sha256)=64 AND bytes>0))
) STRICT;
CREATE TABLE IF NOT EXISTS volume_blocks (
    gid TEXT NOT NULL REFERENCES groups(id),
    hash TEXT NOT NULL CHECK(length(hash)=64),
    body BLOB NOT NULL CHECK(length(body) BETWEEN 1 AND 131072),
    PRIMARY KEY(gid,hash)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS volume_chunks (
    gid TEXT NOT NULL,
    volume TEXT NOT NULL,
    offset INTEGER NOT NULL CHECK(offset>=0 AND offset<16777216 AND offset%131072=0),
    hash TEXT NOT NULL,
    PRIMARY KEY(volume,offset),
    FOREIGN KEY(gid,volume) REFERENCES volumes(gid,id) ON DELETE CASCADE,
    FOREIGN KEY(gid,hash) REFERENCES volume_blocks(gid,hash)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS volume_block_refs ON volume_chunks(gid,hash);
CREATE TABLE IF NOT EXISTS volume_usage (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    bytes INTEGER NOT NULL CHECK(bytes>=0)
) STRICT;
INSERT INTO volume_usage(singleton,bytes) SELECT 1,0 WHERE NOT EXISTS (SELECT 1 FROM volume_usage);
CREATE TRIGGER IF NOT EXISTS charge_block AFTER INSERT ON volume_blocks BEGIN
    UPDATE volume_usage SET bytes=bytes+length(NEW.body) WHERE singleton=1;
END;
CREATE TRIGGER IF NOT EXISTS refund_block AFTER DELETE ON volume_blocks BEGIN
    UPDATE volume_usage SET bytes=bytes-length(OLD.body) WHERE singleton=1;
END;
PRAGMA user_version = 7;
