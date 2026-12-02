'''	Deletion jobs, their scope (which is also their object record), takeover holds and bulk
	submissions (oak-tree/medical-imaging/orthanc-sonador#62; contracts S-1, S-3, S-4, S-5 and S-8 of
	oak-tree/medical-imaging/imaging-development-env#108).

	Every time is written by the database clock (`now()`), never by a process.
'''
from sqlalchemy import Column, BigInteger, Integer, SmallInteger, String, Text, Boolean, DateTime, ForeignKey, Index, text
from sqlalchemy.dialects.postgresql import JSONB

from .base import DbBase
from . import deferred  # noqa: F401  (sonador_storage_identity, referenced below)


# Job states (contract S-1)
JOB_ACCEPTED = 'accepted'
JOB_REMOVING = 'removing'
JOB_PAUSED = 'paused'
JOB_REMOVED = 'removed'
JOB_PURGED = 'purged'
JOB_CANCELLED = 'cancelled'
JOB_SUPERSEDED = 'superseded'
JOB_FAILED_RETRYABLE = 'failed-retryable'
JOB_FAILED_PERMANENT = 'failed-permanent'
JOB_CONFLICT = 'conflict'
JOB_CLOSED_STATES = (JOB_PURGED, JOB_CANCELLED, JOB_SUPERSEDED)
JOB_FAILURE_STATES = (JOB_FAILED_RETRYABLE, JOB_FAILED_PERMANENT)

# State of an instance in the scope (on its DICOM attachment row)
INDEX_PENDING = 'pending'
INDEX_EXECUTING = 'executing'
INDEX_REMOVED = 'index-removed'
INDEX_ABSENT = 'absent'
INDEX_REPLACED = 'replaced'
INDEX_LEFT = 'left'
INDEX_NOT_APPLICABLE = 'n/a'      # attachment rows that are not an instance's DICOM file

# State of a recorded object
OBJECT_PENDING = 'pending'
OBJECT_CONFIRMED = 'confirmed'    # confirmed absent from the store the job is bound to
OBJECT_FAILED = 'failed'          # the provider could not remove it after StorageMaxAttempts
OBJECT_LEFT = 'left'              # its instance was left by a conflict resolution

LEVEL_PATIENT = 0
LEVEL_STUDY = 1
LEVEL_SERIES = 2
LEVEL_INSTANCE = 3

OPEN_JOB_CONDITION = "state NOT IN ('purged', 'cancelled', 'superseded')"


class DeletionSubmission(DbBase):
	'''	A deferred bulk request (contract S-5).
	'''
	__tablename__ = 'sonador_deletion_submission'
	__table_args__ = {'extend_existing': True}

	id = Column(String(36), primary_key=True)
	created_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	requester = Column(JSONB)


class DeletionJob(DbBase):
	'''	A deletion job (contracts S-1, S-2, S-5, S-8). One open job per resource.
	'''
	__tablename__ = 'sonador_deletion_job'
	__table_args__ = (
		Index('uq_sonador_deletion_job_open_resource', 'resource', unique=True, postgresql_where=text(OPEN_JOB_CONDITION)),
		Index('ix_sonador_deletion_job_patient', 'patient_id', postgresql_where=text(OPEN_JOB_CONDITION)),
		Index('ix_sonador_deletion_job_study', 'study_id', postgresql_where=text(OPEN_JOB_CONDITION)),
		Index('ix_sonador_deletion_job_series', 'series_id', postgresql_where=text(OPEN_JOB_CONDITION)),
		Index('ix_sonador_deletion_job_state', 'state'),
		{'extend_existing': True},
	)

	id = Column(String(36), primary_key=True)
	level = Column(SmallInteger, nullable=False)
	resource = Column(String(64), nullable=False)          # Orthanc identifier of the resource
	dicom_uid = Column(String(128))
	# Orthanc identifiers of the resource and its ancestors: one lookup answers for any level
	patient_id = Column(String(64), nullable=False)
	study_id = Column(String(64))
	series_id = Column(String(64))

	state = Column(String(32), nullable=False, default=JOB_ACCEPTED)
	failed_from = Column(String(32))
	priority = Column(Integer, nullable=False, default=0)
	requester = Column(JSONB)
	created_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	completion_at = Column(DateTime(timezone=True))
	error = Column(Text)
	reason = Column(String(64))                            # e.g. storage-slow

	storage_identity = Column(String(64), ForeignKey('sonador_storage_identity.digest'), nullable=False)
	superseded_by = Column(String(36), ForeignKey('sonador_deletion_job.id'))

	# Ownership (S-2)
	generation = Column(BigInteger, nullable=False, default=0)
	owner_epoch = Column(String(36))
	ownership_expires_at = Column(DateTime(timezone=True))

	# Work in progress
	step_size = Column(Integer, nullable=False, default=1)
	overruns = Column(Integer, nullable=False, default=0)
	retry_at = Column(DateTime(timezone=True))
	retry_count = Column(Integer, nullable=False, default=0)
	pause_requested = Column(Boolean, nullable=False, default=False)
	conflict = Column(JSONB)                              # {"Revision": n, "Instances": [{"ID": ..., "Kind": ...}]}
	conflict_revision = Column(Integer, nullable=False, default=0)
	removed_at = Column(DateTime(timezone=True))


class DeletionSubmissionJob(DbBase):
	'''	A job of a submission: a new job, or an open job that the submission attached (S-5).
	'''
	__tablename__ = 'sonador_deletion_submission_job'
	__table_args__ = {'extend_existing': True}

	submission_id = Column(String(36), ForeignKey('sonador_deletion_submission.id', ondelete='CASCADE'), primary_key=True)
	job_id = Column(String(36), ForeignKey('sonador_deletion_job.id', ondelete='CASCADE'), primary_key=True)
	path = Column(String(255), nullable=False)
	position = Column(Integer, nullable=False, default=0)


class DeletionObject(DbBase):
	'''	The scope of a job, which is also its object record: one row per attachment (S-3, S-4),
		written by one `INSERT ... SELECT` in the acceptance transaction.

		The DICOM attachment row of an instance (`owner_level` 3, `attachment_type` 1) carries that
		instance's index state. Every row carries the state of its object in the store.
	'''
	__tablename__ = 'sonador_deletion_object'
	__table_args__ = (
		Index('ix_sonador_deletion_object_job_index', 'job_id', 'index_state'),
		Index('ix_sonador_deletion_object_job_object', 'job_id', 'object_state'),
		Index('ix_sonador_deletion_object_owner', 'job_id', 'owner_internalid'),
		Index('ix_sonador_deletion_object_uuid', 'attachment_uuid'),
		{'extend_existing': True},
	)

	id = Column(BigInteger, primary_key=True, autoincrement=True)
	job_id = Column(String(36), ForeignKey('sonador_deletion_job.id', ondelete='CASCADE'), nullable=False)
	owner_internalid = Column(BigInteger, nullable=False)
	owner_publicid = Column(String(64), nullable=False)
	owner_level = Column(SmallInteger, nullable=False)
	attachment_uuid = Column(String(64), nullable=False)
	attachment_type = Column(Integer, nullable=False)

	index_state = Column(String(16), nullable=False, default=INDEX_NOT_APPLICABLE)
	step = Column(BigInteger)
	generation = Column(BigInteger)
	index_removed_at = Column(DateTime(timezone=True))

	object_state = Column(String(16), nullable=False, default=OBJECT_PENDING)
	attempts = Column(Integer, nullable=False, default=0)
	last_error = Column(Text)
	checked_at = Column(DateTime(timezone=True))
	confirmed_at = Column(DateTime(timezone=True))


class DeletionResource(DbBase):
	'''	The patients, studies and series a job removes, recorded with its scope: the resource, what is
		under it, and the ancestors it is the only child of. Completion is checked against these (S-1),
		and a repeated request is matched against them once the index no longer holds them.
	'''
	__tablename__ = 'sonador_deletion_resource'
	__table_args__ = (
		Index('ix_sonador_deletion_resource_publicid', 'publicid'),
		{'extend_existing': True},
	)

	job_id = Column(String(36), ForeignKey('sonador_deletion_job.id', ondelete='CASCADE'), primary_key=True)
	publicid = Column(String(64), primary_key=True)
	level = Column(SmallInteger, nullable=False)


class DeletionHold(DbBase):
	'''	A takeover hold (S-2): the former owner's epoch and the identifiers of the step it had prepared
		and not marked done.
	'''
	__tablename__ = 'sonador_deletion_hold'
	__table_args__ = (
		Index('ix_sonador_deletion_hold_job', 'job_id'),
		{'extend_existing': True},
	)

	id = Column(BigInteger, primary_key=True, autoincrement=True)
	job_id = Column(String(36), ForeignKey('sonador_deletion_job.id', ondelete='CASCADE'), nullable=False)
	epoch = Column(String(36), nullable=False)
	placed_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	step = Column(JSONB, nullable=False, default=list)    # Orthanc identifiers of the instances
	late_step = Column(String(16), nullable=False, default='possible')
	released_by = Column(String(16))                        # owner, operator or time
	released_at = Column(DateTime(timezone=True))


PROJECTED_STATE_SQL = text('''
	WITH RECURSIVE up AS (
		SELECT internalid, publicid, parentid FROM resources WHERE publicid = :publicid
		UNION ALL
		SELECT r.internalid, r.publicid, r.parentid FROM resources r JOIN up ON r.internalid = up.parentid
	)
	SELECT EXISTS (
		SELECT 1 FROM sonador_deletion_job j
		WHERE j.state NOT IN ('purged', 'cancelled', 'superseded')
			AND (j.resource = :publicid OR j.resource IN (SELECT publicid FROM up))
	)
''')

HIDDEN_STATE = 'deletion-pending'


def projected_state(session, publicid):
	'''	The cache projection of the job record for one resource: `deletion-pending` or None
	'''
	return HIDDEN_STATE if session.execute(PROJECTED_STATE_SQL, {'publicid': publicid}).scalar() else None

