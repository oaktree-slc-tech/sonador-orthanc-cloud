'''	Storage reconciliation runs and their objects (oak-tree/medical-imaging/orthanc-sonador#68; contract
	S-7 of oak-tree/medical-imaging/imaging-development-env#108).

	A run is unfinished while it is `running` or `removing`; a partial unique index allows one
	unfinished run for the deployment. Object names are compared and ordered byte-wise (`COLLATE "C"`),
	which is the order the stores list them in. The times of a run (created, completed, finished, the
	removal request, ownership) are written by the database clock; an object's `last_modified` is the
	modification time the store reported when it was listed.
'''
from sqlalchemy import Column, String, Text, Integer, BigInteger, Boolean, DateTime, ForeignKey, Index, text
from sqlalchemy.dialects.postgresql import JSONB

from .base import DbBase


RUN_RUNNING = 'running'
RUN_COMPLETE = 'complete'
RUN_REMOVING = 'removing'
RUN_FINISHED = 'finished'
RUN_STOPPED = 'stopped'
RUN_UNFINISHED_STATES = (RUN_RUNNING, RUN_REMOVING)

LIST_CANDIDATES = 'candidates'
LIST_PROTECTED = 'protected'
LIST_FOREIGN = 'foreign'
LISTS = (LIST_CANDIDATES, LIST_PROTECTED, LIST_FOREIGN)

OUTCOME_REMOVED = 'removed'
OUTCOME_ABSENT = 'absent'
OUTCOME_SKIPPED = 'skipped'
OUTCOME_FAILED = 'failed'

UNFINISHED_SQL = "state IN ('running', 'removing')"


class ReconcileRun(DbBase):
	__tablename__ = 'sonador_storage_reconcile'
	__table_args__ = (
		Index('uq_sonador_storage_reconcile_unfinished', text("(state IN ('running', 'removing'))"), unique=True,
			postgresql_where=text(UNFINISHED_SQL)),
		{'extend_existing': True},
	)

	id = Column(String(36), primary_key=True)
	state = Column(String(16), nullable=False)
	stopped_from = Column(String(16))
	error = Column(Text)
	storage_identity = Column(String(64), ForeignKey('sonador_storage_identity.digest'), nullable=False)
	retention = Column(JSONB)
	minimum_age_seconds = Column(Integer, nullable=False)
	requester = Column(JSONB)
	created_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	completed_at = Column(DateTime(timezone=True))
	finished_at = Column(DateTime(timezone=True))

	generation = Column(BigInteger, nullable=False, default=0)
	owner_epoch = Column(String(36))
	ownership_expires_at = Column(DateTime(timezone=True))
	cursor = Column(Text)
	failed_batches = Column(Integer, nullable=False, default=0)

	referenced = Column(BigInteger, nullable=False, default=0)
	candidates = Column(BigInteger, nullable=False, default=0)
	protected = Column(BigInteger, nullable=False, default=0)
	foreign = Column(BigInteger, nullable=False, default=0)

	removal_requested_at = Column(DateTime(timezone=True))
	removal_requester = Column(JSONB)
	removal_minimum_age_seconds = Column(Integer)
	removal_single_database = Column(Boolean)


class ReconcileObject(DbBase):
	__tablename__ = 'sonador_storage_reconcile_object'
	__table_args__ = (
		Index('ix_sonador_storage_reconcile_object_list', 'run_id', 'list', text('name COLLATE "C"')),
		{'extend_existing': True},
	)

	run_id = Column(String(36), ForeignKey('sonador_storage_reconcile.id', ondelete='CASCADE'), primary_key=True)
	name = Column(Text(collation='C'), primary_key=True)
	attachment_uuid = Column(String(64))
	size = Column(BigInteger)
	last_modified = Column(DateTime(timezone=True))
	list = Column(String(16), nullable=False)
	outcome = Column(String(16))
	error = Column(Text)
