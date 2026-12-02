"""deletion-guard

The guard in the database (oak-tree/medical-imaging/orthanc-sonador#64, contract S-3, decision
OD-19): a trigger on the `resources` table of the Orthanc index, before INSERT and before UPDATE of
publicid, parentid or resourcetype, and one on `attachedfiles`, before INSERT and UPDATE of a DICOM
file, refuse a row under a resource with an open deletion job. The function takes the patient's
advisory lock in shared mode before it looks for a job; acceptance takes the same lock exclusively
before it records a job's scope. It refuses any guarded write from a transaction that is not at
READ COMMITTED, and advances `sonador_deletion_guard_trip` when it does.

The function is VOLATILE, and each step is a statement of its own, so the lookup made after the
wait for the lock takes a new snapshot and sees a job that committed during the wait.

Both triggers are created disabled. A process with deferred deletion enabled enables them at startup.
The version marker in the function body is what `sonador_orthanc/deferred/guard.py` verifies.

Revision ID: 9e4c1b7a3d58
Revises: 5d9a2c7e4f61
Create Date: 2026-12-01 00:00:00.000000

"""
from alembic import op


revision = '9e4c1b7a3d58'
down_revision = '5d9a2c7e4f61'
branch_labels = None
depends_on = None


GUARD_FUNCTION = r"""
CREATE OR REPLACE FUNCTION sonador_deletion_guard() RETURNS trigger
LANGUAGE plpgsql VOLATILE AS $guard$
DECLARE
    ids text[];
    patient text;
    cur bigint;
    pid text;
    par bigint;
    job text;
BEGIN
    -- sonador_deletion_guard version 1
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        PERFORM nextval('sonador_deletion_guard_trip');
        RAISE EXCEPTION 'sonador-deletion-guard: refused at isolation level %; the guard supports READ COMMITTED only',
            current_setting('transaction_isolation') USING ERRCODE = 'P0001';
    END IF;

    IF TG_TABLE_NAME = 'resources' THEN
        ids := ARRAY[NEW.publicid::text];
        patient := NEW.publicid;
        cur := NEW.parentid;
    ELSE
        IF NEW.filetype <> 1 THEN
            RETURN NEW;
        END IF;
        ids := ARRAY[]::text[];
        cur := NEW.id;
    END IF;

    WHILE cur IS NOT NULL LOOP
        SELECT publicid, parentid INTO pid, par FROM resources WHERE internalid = cur;
        EXIT WHEN pid IS NULL;
        ids := ids || pid::text;
        patient := pid;
        cur := par;
    END LOOP;

    IF patient IS NULL THEN
        RETURN NEW;
    END IF;

    PERFORM pg_advisory_xact_lock_shared(7302, hashtext(patient));

    SELECT id INTO job FROM sonador_deletion_job
    WHERE resource = ANY(ids) AND state NOT IN ('purged', 'cancelled', 'superseded')
    LIMIT 1;
    IF job IS NOT NULL THEN
        RAISE EXCEPTION 'sonador-deletion-guard: the resource is being removed by deletion job %', job
            USING ERRCODE = 'P0001';
    END IF;

    RETURN NEW;
END
$guard$
"""


def upgrade():
    op.execute('CREATE SEQUENCE IF NOT EXISTS sonador_deletion_guard_trip')
    op.execute(GUARD_FUNCTION)
    op.execute('CREATE TRIGGER sonador_deletion_guard BEFORE INSERT OR UPDATE OF publicid, parentid, resourcetype '
        'ON resources FOR EACH ROW EXECUTE PROCEDURE sonador_deletion_guard()')
    op.execute('CREATE TRIGGER sonador_deletion_guard_file BEFORE INSERT OR UPDATE ON attachedfiles '
        'FOR EACH ROW EXECUTE PROCEDURE sonador_deletion_guard()')
    op.execute('ALTER TABLE resources DISABLE TRIGGER sonador_deletion_guard')
    op.execute('ALTER TABLE attachedfiles DISABLE TRIGGER sonador_deletion_guard_file')


def downgrade():
    op.execute('DROP TRIGGER IF EXISTS sonador_deletion_guard_file ON attachedfiles')
    op.execute('DROP TRIGGER IF EXISTS sonador_deletion_guard ON resources')
    op.execute('DROP FUNCTION IF EXISTS sonador_deletion_guard()')
    op.execute('DROP SEQUENCE IF EXISTS sonador_deletion_guard_trip')
