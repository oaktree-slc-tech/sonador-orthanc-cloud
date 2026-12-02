'''	Storage identity, the deployment's pacing rows and the worker identity of each process
	(oak-tree/medical-imaging/orthanc-sonador#67 and oak-tree/medical-imaging/orthanc-sonador#63;
	contracts S-2, S-9 and S-12 of oak-tree/medical-imaging/imaging-development-env#108).

	Every time is written by the database clock (`now()`), never by a process.
'''
from sqlalchemy import Column, String, Boolean, DateTime, Index, text
from sqlalchemy.dialects.postgresql import JSONB

from .base import DbBase


# Pacing rows (S-1, S-12)
PACING_DELETION_STEP = 'deletion-step'
PACING_STORAGE_WRITE = 'storage-write'
PACING_STORAGE_READ = 'storage-read'
PACING_ROWS = (PACING_DELETION_STEP, PACING_STORAGE_WRITE, PACING_STORAGE_READ)



class StorageIdentity(DbBase):
	'''	The canonical fields of a storage identity and their digest. Holds no secret.
	'''
	__tablename__ = 'sonador_storage_identity'
	__table_args__ = {'extend_existing': True}

	digest = Column(String(64), primary_key=True)
	fields = Column(JSONB, nullable=False)
	created_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))


class DeferredPacing(DbBase):
	'''	One row per pacing grant of the deployment. A grant locks the row, and is given only when the
		effective interval has passed since `last_grant_at`.
	'''
	__tablename__ = 'sonador_deferred_pacing'
	__table_args__ = {'extend_existing': True}

	name = Column(String(32), primary_key=True)
	last_grant_at = Column(DateTime(timezone=True))


class DeferredProcess(DbBase):
	'''	The worker identity of each Orthanc process (contract S-2), renewed by a heartbeat. The
		activation rule (S-9) reads it.
	'''
	__tablename__ = 'sonador_deferred_process'
	__table_args__ = (
		Index('ix_sonador_deferred_process_heartbeat_at', 'heartbeat_at'),
		{'extend_existing': True},
	)

	epoch = Column(String(36), primary_key=True)
	hostname = Column(String(255), nullable=False)
	version = Column(String(64), nullable=False)
	started_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	heartbeat_at = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
	stopped_at = Column(DateTime(timezone=True))

	enable = Column(Boolean, nullable=False, default=False)            # Sonador.DeferredDelete.Enable
	worker = Column(Boolean, nullable=False, default=False)            # runs the worker
	refusal_active = Column(Boolean, nullable=False, default=False)    # excluded set loaded and not stale
	provider_active = Column(Boolean, nullable=False, default=False)
	provider_reason = Column(String(255))
	storage_identity = Column(String(64))
	transaction_mode = Column(String(32))                              # PostgreSQL.TransactionMode
	intervals = Column(JSONB, nullable=False, default=dict)            # configured pacing intervals, ms
	capabilities = Column(JSONB, nullable=False, default=dict)
