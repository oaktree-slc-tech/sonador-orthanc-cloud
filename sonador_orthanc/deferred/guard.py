'''	The guard in the database: verification, enabling, status and disabling
	(oak-tree/medical-imaging/orthanc-sonador#64, FR-8 to FR-12; contract S-3).

	Migration `9e4c1b7a3d58` creates the function, the sequence and the two triggers, disabled. A
	process with deferred deletion enabled enables them at startup and tries again later if it
	cannot. Acceptance, each claim and each step preparation verify the guard in their own
	transaction; when the check fails nothing is accepted, claimed or sent.
'''
import logging

from sqlalchemy import text

logger = logging.getLogger(__name__)


FUNCTION = 'sonador_deletion_guard'
TRIGGER_RESOURCES = 'sonador_deletion_guard'
TRIGGER_FILES = 'sonador_deletion_guard_file'
SEQUENCE = 'sonador_deletion_guard_trip'
VERSION = 1
VERSION_MARKER = '-- sonador_deletion_guard version %d' % VERSION

# Schema version and patch level of the PostgreSQL index plugin (global properties 1 and 4) on which
# the write paths were checked (V-20 of oak-tree/medical-imaging/imaging-development-env#107:
# index plugin 10.2 and 10.3). Patch level 11 (index plugin 11.0, orthancteam/orthanc:26.11.0) changes
# only DeleteResource, which records a deleted resource only when its row was found, and adds an index
# on AttachedFiles.uuid; no resource or attachment write path changes.
VERIFIED_INDEX_SCHEMAS = {(6, 10), (6, 11)}

TRIGGERS_SQL = text('''
	SELECT t.tgname, c.relname, t.tgenabled FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
	WHERE t.tgname IN (:r, :f) AND NOT t.tgisinternal
''')
FUNCTION_SQL = text("SELECT prosrc FROM pg_proc WHERE proname = :name")
INDEX_SCHEMA_SQL = text('SELECT property, value FROM globalproperties WHERE property IN (1, 4)')


class GuardState:
	def __init__(self, installed, enabled, version, index_verified, index_schema, reason):
		self.installed, self.enabled, self.version = installed, enabled, version
		self.index_verified, self.index_schema, self.reason = index_verified, index_schema, reason

	@property
	def ok(self):
		return self.reason is None


def read_state(session):
	triggers = {(r[0], r[1]): r[2] for r in session.execute(TRIGGERS_SQL, {'r': TRIGGER_RESOURCES, 'f': TRIGGER_FILES})}
	on_resources = triggers.get((TRIGGER_RESOURCES, 'resources'))
	on_files = triggers.get((TRIGGER_FILES, 'attachedfiles'))
	installed = on_resources is not None and on_files is not None
	# 'O' fires in origin and local mode, 'A' always; 'D' disabled, 'R' replica only
	enabled = installed and on_resources in ('O', 'A') and on_files in ('O', 'A')

	src = session.execute(FUNCTION_SQL, {'name': FUNCTION}).scalar()
	version = VERSION if src and VERSION_MARKER in src else (0 if src else None)

	props = {int(k): v for k, v in session.execute(INDEX_SCHEMA_SQL)}
	try:
		schema = (int(props.get(1)), int(props.get(4)))
	except (TypeError, ValueError):
		schema = None
	index_verified = schema in VERIFIED_INDEX_SCHEMAS

	reason = None
	if not installed or version is None:
		reason = 'not installed'
	elif version != VERSION:
		reason = 'unexpected version'
	elif not enabled:
		reason = 'disabled'
	elif not index_verified:
		reason = 'index plugin schema %s is not one this release has verified' % (schema,)
	return GuardState(installed, enabled, version, index_verified, schema, reason)


def verify(session):
	'''	@returns (ok, reason), in the caller's transaction (FR-10)
	'''
	state = read_state(session)
	return state.ok, state.reason


def enable(sessionmaker, lock_timeout_ms=2000):
	'''	Enable both triggers under a short `lock_timeout` (FR-11). Returns True when they are enabled.
	'''
	try:
		with sessionmaker() as session:
			state = read_state(session)
			if not state.installed or state.version != VERSION:
				logger.error('Deletion guard: %s; run the plugin migrations (alembic upgrade head)' % state.reason)
				return False
			if state.enabled:
				return True
			session.execute(text("SET LOCAL lock_timeout = '%dms'" % int(lock_timeout_ms)))
			session.execute(text('ALTER TABLE resources ENABLE TRIGGER %s' % TRIGGER_RESOURCES))
			session.execute(text('ALTER TABLE attachedfiles ENABLE TRIGGER %s' % TRIGGER_FILES))
			session.commit()
		logger.warning('Deletion guard enabled')
		return True
	except Exception as err:
		logger.error('Deletion guard could not be enabled, will try again: %s' % err)
		return False


QUIESCENT_SQL = text('''
	SELECT
		(SELECT count(*) FROM sonador_deletion_object o JOIN sonador_deletion_job j ON j.id = o.job_id
			WHERE o.index_state = 'executing' AND j.state NOT IN ('purged', 'cancelled', 'superseded')) AS executing,
		(SELECT count(*) FROM sonador_deletion_hold h WHERE h.released_at IS NULL) AS holds,
		(SELECT count(*) FROM sonador_deletion_job WHERE state NOT IN ('purged', 'cancelled', 'superseded')) AS open_jobs
''')


def status(session):
	'''	`GET /sonador/deletions/guard` (FR-12): the state of the guard and whether the deployment is quiescent
	'''
	from .registry import live_processes
	state = read_state(session)
	q = session.execute(QUIESCENT_SQL).first()
	processes = live_processes(session)
	enabled_anywhere = [p['hostname'] for p in processes if p['enable']]
	workers = [p['hostname'] for p in processes if p['worker']]
	trip = session.execute(text('SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM %s' % SEQUENCE)).scalar() \
		if state.installed else None
	return {
		'Installed': state.installed,
		'Enabled': state.enabled,
		'Version': state.version,
		'IndexVerified': state.index_verified,
		'IndexSchema': list(state.index_schema) if state.index_schema else None,
		'Reason': state.reason,
		'Quiescent': not enabled_anywhere and not workers and q.executing == 0 and q.holds == 0,
		'ExecutingSteps': q.executing,
		'OpenHolds': q.holds,
		'OpenJobs': q.open_jobs,
		'EnabledOn': enabled_anywhere,
		'WorkersRunning': workers,
		'Trips': trip,
	}


def disable(session):
	'''	`POST /sonador/deletions/guard/disable` (FR-11): refused while a job is open or a live process
		reports deferred deletion enabled. Takes the admissions lock, so no job is accepted meanwhile.

		@returns (ok, reason)
	'''
	from .jobs import LOCK_NAMESPACE, LOCK_ADMISSIONS
	from .registry import live_processes
	session.execute(text('SELECT pg_advisory_xact_lock(:ns, :k)'), {'ns': LOCK_NAMESPACE, 'k': LOCK_ADMISSIONS})
	q = session.execute(QUIESCENT_SQL).first()
	if q.open_jobs:
		return False, 'a deletion job is open'
	enabled = [p['hostname'] for p in live_processes(session) if p['enable']]
	if enabled:
		return False, 'deferred deletion is enabled on %s' % ', '.join(enabled)
	session.execute(text('ALTER TABLE resources DISABLE TRIGGER %s' % TRIGGER_RESOURCES))
	session.execute(text('ALTER TABLE attachedfiles DISABLE TRIGGER %s' % TRIGGER_FILES))
	return True, None
