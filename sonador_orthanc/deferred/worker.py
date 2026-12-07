'''	The worker of deferred deletion (oak-tree/medical-imaging/orthanc-sonador#63; contracts S-1, S-2, S-3,
	S-4 and S-12 of oak-tree/medical-imaging/imaging-development-env#108).

	A worker claims a job bound to the storage identity of its own provider, removes the instances of
	the job's scope from Orthanc in small paced steps, and reports the job complete only when the
	index rows, the cache rows and the recorded objects are confirmed gone.

	* No database transaction is held across a call to Orthanc, a call to the store, or a pause (AR-1).
	* Every write to a job is conditional on the generation the worker holds (AR-2).
	* A step deletes only instance identifiers recorded at acceptance and checked, in the transaction
	  that prepares the step, to be the stored instance recorded. Between the check and the delete,
	  the guard in the database keeps a recorded identifier from being bound to a new instance.
'''
import json, threading, time, logging

from sqlalchemy import text

from ..db.deletion import JOB_ACCEPTED, JOB_REMOVING, JOB_REMOVED, JOB_PURGED, JOB_CONFLICT, JOB_FAILED_RETRYABLE, \
	JOB_FAILED_PERMANENT, DeletionJob
from ..db.deferred import PACING_DELETION_STEP
from .jobs import LOCK_NAMESPACE, LOCK_CLAIMS, unproject_hidden_state, lock_visibility, job_patient
from .pacing import effective_interval_ms, INTERVAL_DELETION_STEP, ensure_rows_once, LOCK_ROW_SQL, GRANT_SQL
from . import guard

logger = logging.getLogger(__name__)

BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600
OVERRUNS_TO_FAIL = 3
CONFIRM_BATCH = 50
UNKNOWN_ROUNDS_TO_FAIL = 20
CACHE_ROUNDS_TO_FAIL = 120

RETRY_DUE_SQL = text('''
	UPDATE sonador_deletion_job SET state = coalesce(failed_from, 'removing'), failed_from = NULL, retry_at = NULL,
		reason = NULL, error = NULL, overruns = 0, step_size = 1
	WHERE state = 'failed-retryable' AND retry_at IS NOT NULL AND retry_at <= now() AND storage_identity = :identity
''')

RUNNING_SQL = text('''
	SELECT count(*) FROM sonador_deletion_job
	WHERE state IN ('removing', 'removed') AND ownership_expires_at > now()
''')

CLAIM_SQL = text('''
	SELECT j.id FROM sonador_deletion_job j
	WHERE j.state IN ('accepted', 'removing', 'removed') AND j.storage_identity = :identity
		AND (j.owner_epoch IS NULL OR j.ownership_expires_at IS NULL OR j.ownership_expires_at <= now())
		AND NOT EXISTS (
			SELECT 1 FROM sonador_deletion_job d
			WHERE d.id <> j.id AND d.state NOT IN ('purged', 'cancelled', 'superseded')
				AND ((j.level = 0 AND d.patient_id = j.resource) OR (j.level = 1 AND d.study_id = j.resource)
					OR (j.level = 2 AND d.series_id = j.resource))
				AND d.resource <> j.resource)
	ORDER BY j.priority DESC, j.created_at ASC
	LIMIT 1 FOR UPDATE OF j SKIP LOCKED
''')

STALE_STEP_SQL = text('''
	SELECT owner_publicid FROM sonador_deletion_object
	WHERE job_id = :job AND index_state = 'executing' AND owner_level = 3 AND attachment_type = 1
	ORDER BY owner_publicid
''')

NEXT_INSTANCES_SQL = text('''
	SELECT id, owner_internalid, owner_publicid, attachment_uuid, index_state, generation FROM sonador_deletion_object
	WHERE job_id = :job AND owner_level = 3 AND attachment_type = 1
		AND (index_state = 'pending' OR (index_state = 'executing' AND (generation IS NULL OR generation <> :generation)))
	ORDER BY id LIMIT :n FOR UPDATE
''')

STORED_SQL = text('''
	SELECT r.internalid, a.uuid FROM resources r LEFT JOIN attachedfiles a ON a.id = r.internalid AND a.filetype = 1
	WHERE r.publicid = :publicid AND r.resourcetype = 3
''')

LEFT_UNDER_SQL = text('''
	WITH RECURSIVE down AS (
		SELECT internalid, publicid, resourcetype FROM resources WHERE publicid = :resource
		UNION ALL
		SELECT c.internalid, c.publicid, c.resourcetype FROM resources c JOIN down d ON c.parentid = d.internalid
	)
	SELECT d.publicid FROM down d
	WHERE d.resourcetype = 3 AND NOT EXISTS (
		SELECT 1 FROM sonador_deletion_object o WHERE o.job_id = :job AND o.owner_publicid = d.publicid AND o.owner_level = 3
			AND o.attachment_type = 1 AND o.index_state = 'left')
	ORDER BY d.publicid LIMIT 1000
''')

# What a job removed, by level: the instances it removed from the index, and the patients, studies and
# series recorded at acceptance that the index no longer holds (one kept by a resolution is excluded)
REMOVED_INSTANCES = '''SELECT o.owner_publicid FROM sonador_deletion_object o WHERE o.job_id = :job AND o.owner_level = 3
	AND o.attachment_type = 1 AND o.index_state IN ('index-removed', 'absent')'''
REMOVED_RESOURCES = '''SELECT d.publicid FROM sonador_deletion_resource d WHERE d.job_id = :job AND d.level = %d
	AND NOT EXISTS (SELECT 1 FROM resources r WHERE r.publicid = d.publicid)'''


def related_tables(cachemodel):
	'''	(table, column) of the cache row of a level and of every row keyed to it by UID: private and
		date/time tags, comments, user and group ACL policies and reviewer worklist items. The same
		models the cache removal deletes from (`cache_related_row_deletes`).
	'''
	pairs = [(cachemodel.__tablename__, 'uid')]
	for attr in ('privatetags_resource_model', 'datetime_resource_model'):
		model = getattr(cachemodel, attr, None)
		if model is not None:
			pairs.append((model.__tablename__, 'uid'))
	comment_model = getattr(cachemodel, 'comment_model', None)
	if comment_model is not None:
		column = getattr(comment_model, comment_model.resource_foreignkey_attr).property.columns[0].name
		pairs.append((comment_model.__tablename__, column))
	for attr in ('group_acl_model', 'user_acl_model', 'worklist_reviewer_model'):
		model = getattr(cachemodel, attr, None)
		if model is not None:
			pairs.append((model.__tablename__, 'resource'))
	return pairs


_CLEANUP_SQL = None

# Recorded resources the job removed that are absent from the index: their cache and related rows are
# removed by the worker when the process that removed them did not (S-1)
ABSENT_INSTANCES = REMOVED_INSTANCES + ' AND NOT EXISTS (SELECT 1 FROM resources r WHERE r.publicid = o.owner_publicid)'


def repair_left_rows(session, job_id):
	'''	Remove the cache rows and related rows (private and date/time tags, comments, ACL policies,
		reviewer worklist items) of resources the job removed and that are absent from the index.

		They are normally removed by the change callbacks of the Orthanc process that removed the
		resource; a process that stopped after its native call never runs them. Only rows of recorded
		resources genuinely absent from the index are touched, each at its own level, so live, replaced
		and out-of-scope resources keep theirs:

		* nothing is removed through a descendant: no descendant cleanup, and a parent's cache row is
		  removed only when the lock statement returned it and no child cache row remains, so the
		  `parent_id` cascade reaches nothing; a child row inserted meanwhile waits on that lock. A
		  parent that still has a child cache row is left whole, related rows included, and the
		  completion check keeps the job from `removed`.
		* a parent whose cache row was not there when locked is not deleted: only its related rows go,
		  each statement conditional on the cache row still being absent, so a parent row created
		  concurrently keeps them.
		* the caller holds the job's row lock (`_own`), so a worker that lost the job cannot interleave.
		* every statement is idempotent: an interrupted repair is repeated safely.

		@returns int: number of resources whose rows were removed
	'''
	from sqlalchemy import delete as sql_delete, exists, select
	from ..db.cache import CachePatient, CacheStudy, CacheSeries, CacheInstance
	from ..tasks.maintenance.cache import cache_related_row_deletes
	children = {CachePatient: CacheStudy, CacheStudy: CacheSeries, CacheSeries: CacheInstance}
	repaired = 0
	# Bottom up: a parent is considered after the rows of its eligible children are gone
	for level, model in ((3, CacheInstance), (2, CacheSeries), (1, CacheStudy), (0, CachePatient)):
		absent = ABSENT_INSTANCES if level == 3 else REMOVED_RESOURCES % level
		left = set()
		for table, column in related_tables(model):
			left.update(r[0] for r in session.execute(text('SELECT DISTINCT %s FROM %s WHERE %s IN (%s)' % (column, table, column, absent)),
				{'job': job_id}))
		for uid in sorted(left):
			child = children.get(model)
			if child is not None:
				# Lock the cache row: a child row inserted meanwhile waits for this transaction (its key check)
				locked = session.execute(select(model.uid).where(model.uid == uid).with_for_update()).first()
				if locked is None:
					# No row was locked: leave the cache row alone, and remove a related row only while no
					# cache row of the resource exists, in the statement that removes it
					absent_row = ~exists().where(model.uid == uid)
					for statement in cache_related_row_deletes(model, uid):
						session.execute(statement.where(absent_row).execution_options(synchronize_session=False))
					repaired += 1
					continue
				if session.execute(select(exists().where(child.parent_id == uid))).scalar():
					continue
			session.execute(sql_delete(model).where(model.uid == uid).execution_options(synchronize_session=False))
			for statement in cache_related_row_deletes(model, uid):
				session.execute(statement.execution_options(synchronize_session=False))
			repaired += 1
	return repaired


def cleanup_left_sql():
	'''	One statement naming each table that still holds a row of something the job removed (S-1)
	'''
	global _CLEANUP_SQL
	if _CLEANUP_SQL is None:
		from ..db.cache import CachePatient, CacheStudy, CacheSeries, CacheInstance
		parts = []
		for level, model in ((0, CachePatient), (1, CacheStudy), (2, CacheSeries), (3, CacheInstance)):
			removed = REMOVED_INSTANCES if level == 3 else REMOVED_RESOURCES % level
			for table, column in related_tables(model):
				parts.append("SELECT '%s' AS t WHERE EXISTS (SELECT 1 FROM %s WHERE %s IN (%s))" % (table, table, column, removed))
		_CLEANUP_SQL = text('\nUNION ALL\n'.join(parts))
	return _CLEANUP_SQL

PENDING_OBJECTS_SQL = text('''
	SELECT o.id, o.attachment_uuid, o.attachment_type, o.attempts, o.owner_publicid, o.owner_level,
		coalesce(i.index_removed_at, o.index_removed_at, j.removed_at) AS removed_at,
		EXISTS (SELECT 1 FROM resources r WHERE r.publicid = o.owner_publicid) AS owner_in_index,
		EXISTS (SELECT 1 FROM attachedfiles a WHERE a.uuid = o.attachment_uuid) AS attachment_in_index
	FROM sonador_deletion_object o
	JOIN sonador_deletion_job j ON j.id = o.job_id
	LEFT JOIN sonador_deletion_object i ON i.job_id = o.job_id AND i.owner_publicid = o.owner_publicid
		AND i.owner_level = 3 AND i.attachment_type = 1
	WHERE o.job_id = :job AND o.object_state = 'pending'
	ORDER BY o.id LIMIT :n
''')


def backoff_seconds(retry_count):
	return min(BACKOFF_BASE_SECONDS * (2 ** max(retry_count, 0)), BACKOFF_MAX_SECONDS)


class LostJob(Exception):
	'''	The generation the worker holds is no longer the job's
	'''


class Worker:
	def __init__(self, runtime, native_delete=None, monotonic=time.monotonic):
		self.runtime = runtime
		self.settings = runtime.settings
		self.sessionmaker = runtime.sessionmaker
		self.epoch = runtime.registry.epoch
		self.native_delete = native_delete or self._native_delete
		self.monotonic = monotonic
		self.owned = {}           # job id -> generation
		self.turn = 0
		self.unknown_rounds = {}
		self.cache_rounds = {}
		self.stopping = False
		self.busy = threading.Lock()       # held while the loop works on a job
		self.interval = 0.5

	# Orthanc

	@staticmethod
	def _native_delete(publicids):
		'''	The native bulk delete. `orthanc.RestApiPost()` calls the built-in REST API, beneath the
			plugin's own wrapper on the route.
		'''
		import orthanc
		orthanc.RestApiPost('/tools/bulk-delete', json.dumps({'Resources': list(publicids)}))

	# Loop

	def run_once(self):
		with self.busy:
			if self.stopping:
				return
			self._run_once()

	def _run_once(self):
		self.claim()
		if not self.owned:
			return
		ids = sorted(self.owned)
		job_id = ids[self.turn % len(ids)]
		self.turn += 1
		try:
			self.work(job_id)
		except LostJob:
			self.owned.pop(job_id, None)
		except Exception as err:
			logger.error('Deletion job %s: %s' % (job_id, err), exc_info=True)

	def stop(self):
		'''	A clean stop releases the jobs this worker owns, and a released job is claimed with no hold
			(S-2). That needs the worker to be quiescent: when it is still working on a job, or a job has
			a prepared step whose outcome was not recorded, nothing is released. The ownership of those
			jobs then expires, and the next owner takes them over with a hold.

			@returns True when every owned job was released
		'''
		self.stopping = True
		if not self.busy.acquire(blocking=False):
			logger.error('Deferred deletion: the worker is still in a step at shutdown; its jobs are not released '
				'and will be taken over with a hold when their ownership expires')
			return False
		released = True
		try:
			for job_id, generation in list(self.owned.items()):
				try:
					with self.sessionmaker() as session:
						prepared = session.execute(text('''SELECT count(*) FROM sonador_deletion_object
							WHERE job_id = :job AND index_state = 'executing' AND generation = :g'''), {'job': job_id, 'g': generation}).scalar()
						if prepared:
							logger.error('Deletion job %s has a prepared step with no recorded outcome; not released' % job_id)
							released = False
							continue
						session.execute(text('''UPDATE sonador_deletion_job SET owner_epoch = NULL, ownership_expires_at = NULL
							WHERE id = :job AND generation = :g AND owner_epoch = :epoch'''), {'job': job_id, 'g': generation, 'epoch': self.epoch})
						session.commit()
				except Exception as err:
					released = False
					logger.error('Deletion job %s could not be released: %s' % (job_id, err))
			self.owned.clear()
		finally:
			self.busy.release()
		return released

	# Claim (S-1, S-2)

	def claim(self):
		provider = self.runtime.storage
		if not provider.active:
			return None
		with self.sessionmaker() as session:
			session.execute(text('SELECT pg_advisory_xact_lock(:ns, :k)'), {'ns': LOCK_NAMESPACE, 'k': LOCK_CLAIMS})
			ok, _ = guard.verify(session)
			if not ok:
				session.rollback()
				return None
			session.execute(RETRY_DUE_SQL, {'identity': provider.identity})
			if session.execute(RUNNING_SQL).scalar() >= self.settings.MaxRunningJobs:
				session.commit()
				return None
			row = session.execute(CLAIM_SQL, {'identity': provider.identity}).first()
			if row is None:
				session.commit()
				return None
			job = session.get(DeletionJob, row[0])
			former = job.owner_epoch
			if former is not None:
				# Ownership expired without a release: the former owner may still send the step it prepared
				step = [r[0] for r in session.execute(STALE_STEP_SQL, {'job': job.id})]
				session.execute(text('''INSERT INTO sonador_deletion_hold (job_id, epoch, placed_at, step, late_step)
					VALUES (:job, :epoch, now(), CAST(:step AS jsonb), 'possible')'''),
					{'job': job.id, 'epoch': former, 'step': json.dumps(step)})
				logger.warning('Deletion job %s taken over from %s; hold placed on %d instance(s)' % (job.id, former, len(step)))
			job.generation = (job.generation or 0) + 1
			job.owner_epoch = self.epoch
			session.flush()
			session.execute(text("UPDATE sonador_deletion_job SET ownership_expires_at = now() + make_interval(secs => :s) WHERE id = :id"),
				{'s': self.settings.OwnershipSeconds, 'id': job.id})
			job.step_size = 1
			job.overruns = 0
			if job.state == JOB_ACCEPTED:
				job.state = JOB_REMOVING
			generation = job.generation
			session.commit()
		self.owned[row[0]] = generation
		return row[0]

	def _own(self, session, job_id, lock=True):
		'''	The job, locked, if this worker still owns it; otherwise LostJob after recording a late step
		'''
		generation = self.owned[job_id]
		q = session.query(DeletionJob).filter(DeletionJob.id == job_id)
		job = (q.with_for_update() if lock else q).first()
		if job is None or job.generation != generation or job.owner_epoch != self.epoch:
			raise LostJob(job_id)
		return job

	def _renew(self, session, job):
		session.execute(text("UPDATE sonador_deletion_job SET ownership_expires_at = now() + make_interval(secs => :s) WHERE id = :id AND generation = :g"),
			{'s': self.settings.OwnershipSeconds, 'id': job.id, 'g': job.generation})

	def _report_lost(self, job_id, sent):
		'''	The former owner records whether it sent the step it had prepared (S-2)
		'''
		with self.sessionmaker() as session:
			session.execute(text('''UPDATE sonador_deletion_hold SET late_step = :late, released_by = 'owner', released_at = now()
				WHERE job_id = :job AND epoch = :epoch AND released_at IS NULL'''),
				{'late': 'sent' if sent else 'not-sent', 'job': job_id, 'epoch': self.epoch})
			session.commit()
		self.owned.pop(job_id, None)

	# Work on one job

	def work(self, job_id):
		try:
			with self.sessionmaker() as session:
				job = self._own(session, job_id, lock=False)
				state = job.state
				session.commit()
		except LostJob:
			# No step is in hand here: the former owner records that it sent none
			self._report_lost(job_id, sent=False)
			raise
		if state == JOB_REMOVING:
			return self.step(job_id)
		if state == JOB_REMOVED:
			return self.confirm(job_id)
		# Paused, failed, in conflict or finished: release
		generation = self.owned.pop(job_id, None)
		with self.sessionmaker() as session:
			session.execute(text('''UPDATE sonador_deletion_job SET owner_epoch = NULL, ownership_expires_at = NULL
				WHERE id = :id AND generation = :g AND owner_epoch = :epoch'''), {'id': job_id, 'g': generation, 'epoch': self.epoch})
			session.commit()

	def _grant_step(self, session):
		'''	The deployment's step pacing row, in the preparing transaction (S-1). Returns True when due.
		'''
		interval_ms = effective_interval_ms(session, self.settings.ThrottleMs, INTERVAL_DELETION_STEP)
		if interval_ms <= 0:
			return True, 0
		ensure_rows_once(session, self.sessionmaker)
		locked = session.execute(LOCK_ROW_SQL, {'name': PACING_DELETION_STEP, 'interval_s': interval_ms / 1000.0}).first()
		if locked is None:
			from .pacing import ensure_rows
			ensure_rows(session)
			locked = session.execute(LOCK_ROW_SQL, {'name': PACING_DELETION_STEP, 'interval_s': interval_ms / 1000.0}).first()
		due, _ = locked
		if not due:
			return False, interval_ms
		session.execute(GRANT_SQL, {'name': PACING_DELETION_STEP})
		return True, interval_ms

	def step(self, job_id):
		try:
			return self._step(job_id)
		except LostJob:
			if job_id in self.owned:
				self._report_lost(job_id, sent=False)
			raise

	def _step(self, job_id):
		asked = self.monotonic()
		with self.sessionmaker() as session:
			ok, why = guard.verify(session)
			if not ok:
				session.rollback()
				return
			job = self._own(session, job_id)
			if job.state != JOB_REMOVING:
				session.commit()
				return
			granted, interval_ms = self._grant_step(session)
			if not granted:
				session.rollback()
				return
			step_no = int(time.time() * 1000)
			rows = session.execute(NEXT_INSTANCES_SQL, {'job': job.id, 'generation': job.generation, 'n': max(job.step_size, 1)}).fetchall()
			if not rows:
				session.commit()
				return self.complete_index(job_id)

			executing, replaced = [], []
			for r in rows:
				stored = session.execute(STORED_SQL, {'publicid': r.owner_publicid}).first()
				if stored is None:
					session.execute(text("UPDATE sonador_deletion_object SET index_state = 'absent', index_removed_at = now() WHERE id = :id"), {'id': r.id})
				elif stored[0] == r.owner_internalid and stored[1] == r.attachment_uuid:
					session.execute(text("UPDATE sonador_deletion_object SET index_state = 'executing', step = :s, generation = :g WHERE id = :id"),
						{'s': step_no, 'g': job.generation, 'id': r.id})
					executing.append(r.owner_publicid)
				else:
					session.execute(text("UPDATE sonador_deletion_object SET index_state = 'replaced' WHERE id = :id"), {'id': r.id})
					replaced.append(r.owner_publicid)
			if replaced:
				job.conflict_revision = (job.conflict_revision or 0) + 1
				job.conflict = {'Revision': job.conflict_revision, 'Instances': [{'ID': p, 'Kind': 'replaced'} for p in replaced]}
				job.state = JOB_CONFLICT
				session.execute(text('''UPDATE sonador_deletion_object SET index_state = 'pending', step = NULL, generation = NULL
					WHERE job_id = :job AND index_state = 'executing' AND step = :s'''), {'job': job.id, 's': step_no})
				session.commit()
				logger.warning('Deletion job %s: %d instance(s) stored again since acceptance; conflict' % (job.id, len(replaced)))
				return
			self._renew(session, job)
			step_size, budget = job.step_size, self.settings.StepBudgetMs
			session.commit()

		if not executing:
			return
		# A step is not sent more than one interval after its pacing time (S-1)
		if interval_ms and (self.monotonic() - asked) * 1000 > interval_ms:
			with self.sessionmaker() as session:
				job = self._own(session, job_id)
				session.execute(text('''UPDATE sonador_deletion_object SET index_state = 'pending', step = NULL, generation = NULL
					WHERE job_id = :job AND step = :s AND index_state = 'executing' '''), {'job': job_id, 's': step_no})
				job.step_size = max(1, job.step_size // 2)
				session.commit()
			return

		started = self.monotonic()
		sent_error = None
		try:
			self.native_delete(executing)
		except Exception as err:
			sent_error = err
		elapsed_ms = (self.monotonic() - started) * 1000

		try:
			with self.sessionmaker() as session:
				job = self._own(session, job_id)
				if sent_error is None:
					session.execute(text('''UPDATE sonador_deletion_object SET index_state = 'index-removed', index_removed_at = now()
						WHERE job_id = :job AND step = :s AND index_state = 'executing' '''), {'job': job_id, 's': step_no})
				if elapsed_ms <= budget / 2:
					job.step_size = min(job.step_size * 2, self.settings.MaxStepInstances)
					job.overruns = 0
				elif elapsed_ms > budget:
					if job.step_size <= 1:
						job.overruns += 1
					else:
						job.overruns = 0
					job.step_size = max(1, job.step_size // 2)
				if sent_error is not None:
					self._fail(session, job, JOB_FAILED_RETRYABLE, 'native-delete', str(sent_error))
				elif job.overruns >= OVERRUNS_TO_FAIL:
					self._fail(session, job, JOB_FAILED_RETRYABLE, 'storage-slow',
						'Three one-instance steps in a row overran StepBudgetMs (%d ms)' % budget)
				self._renew(session, job)
				session.commit()
		except LostJob:
			self._report_lost(job_id, sent=True)
			raise

	def _fail(self, session, job, state, reason, error):
		job.failed_from = job.state
		job.state = state
		job.reason = reason
		job.error = error
		job.retry_count = (job.retry_count or 0) + 1
		if state == JOB_FAILED_RETRYABLE:
			session.flush()
			session.execute(text("UPDATE sonador_deletion_job SET retry_at = now() + make_interval(secs => :s) WHERE id = :id"),
				{'s': backoff_seconds(job.retry_count - 1), 'id': job.id})
		logger.error('Deletion job %s: %s (%s)' % (job.id, state, reason))

	# Completion of the index work (S-1, S-3)

	def complete_index(self, job_id):
		with self.sessionmaker() as session:
			job = self._own(session, job_id)
			if job.state != JOB_REMOVING:
				session.commit()
				return
			left_over = [r[0] for r in session.execute(LEFT_UNDER_SQL, {'resource': job.resource, 'job': job.id})]
			if left_over:
				job.conflict_revision = (job.conflict_revision or 0) + 1
				job.conflict = {'Revision': job.conflict_revision, 'Instances': [{'ID': p, 'Kind': 'outside-scope'} for p in left_over]}
				job.state = JOB_CONFLICT
				session.commit()
				logger.warning('Deletion job %s: %d instance(s) under the resource are outside the scope; conflict' % (job.id, len(left_over)))
				return
			tables = [r[0] for r in session.execute(cleanup_left_sql(), {'job': job.id})]
			if tables:
				repaired = repair_left_rows(session, job.id)
				if repaired:
					logger.warning('Deletion job %s: removed the cache rows of %d resource(s) absent from the index' % (job.id, repaired))
				tables = [r[0] for r in session.execute(cleanup_left_sql(), {'job': job.id})]
			if tables:
				rounds = self.cache_rounds[job.id] = self.cache_rounds.get(job.id, 0) + 1
				if rounds >= CACHE_ROUNDS_TO_FAIL:
					self._fail(session, job, JOB_FAILED_RETRYABLE, 'cache-cleanup',
						'Rows of removed resources remain in %s' % ', '.join(sorted(set(tables))))
					self.cache_rounds.pop(job.id, None)
				self._renew(session, job)
				session.commit()
				return
			self.cache_rounds.pop(job.id, None)
			job.state = JOB_REMOVED
			session.flush()
			session.execute(text('UPDATE sonador_deletion_job SET removed_at = now() WHERE id = :id'), {'id': job.id})
			self._renew(session, job)
			session.commit()
			logger.warning('Deletion job %s: removed from the index' % job.id)

	# Confirmation of the recorded objects (S-4)

	def confirm(self, job_id):
		storage = self.runtime.storage
		provider = storage.provider
		with self.sessionmaker() as session:
			job = self._own(session, job_id)
			if job.storage_identity != storage.identity or not storage.active:
				# Nothing is confirmed or removed against another store, or through an inactive provider
				session.commit()
				return
			rows = session.execute(PENDING_OBJECTS_SQL, {'job': job.id, 'n': CONFIRM_BATCH}).fetchall()
			grace = self.settings.PurgeGraceSeconds
			now = session.execute(text('SELECT now()')).scalar()
			self._renew(session, job)
			session.commit()

		if not rows:
			return self.finish(job_id)

		confirmed, failed, attempted, unknown = [], [], {}, 0
		to_remove, retained = [], []
		for r in rows:
			if r.owner_in_index:
				# Its resource was kept (left by a resolution, or a parent of instances left): the object
				# stays, and is accounted for as left
				retained.append(r.id)
				continue
			names = provider.names(r.attachment_uuid, r.attachment_type)
			states = provider.stat(names)
			if all(s.state == 'absent' for s in states):
				confirmed.append(r.id)
			elif any(s.state == 'unknown' for s in states):
				unknown += 1
			elif r.removed_at is not None and (now - r.removed_at).total_seconds() >= grace and not r.attachment_in_index:
				to_remove.append((r, [s.name for s in states if s.state == 'present']))

		for r, names in to_remove:
			results = provider.remove(names)
			if all(x.removed for x in results):
				attempted[r.id] = (r.attempts + 1, None)
			else:
				attempted[r.id] = (r.attempts + 1, '; '.join('%s: %s' % (x.name, x.error) for x in results if not x.removed))

		try:
			with self.sessionmaker() as session:
				job = self._own(session, job_id)
				if confirmed:
					session.execute(text("UPDATE sonador_deletion_object SET object_state = 'confirmed', confirmed_at = now(), checked_at = now() "
						"WHERE id = ANY(:ids)"), {'ids': confirmed})
				if retained:
					session.execute(text("UPDATE sonador_deletion_object SET object_state = 'left', checked_at = now() "
						"WHERE id = ANY(:ids) AND object_state = 'pending'"), {'ids': retained})
				for oid, (attempts, error) in attempted.items():
					state = 'failed' if (error and attempts >= self.settings.StorageMaxAttempts) else 'pending'
					session.execute(text("UPDATE sonador_deletion_object SET attempts = :a, last_error = :e, object_state = :st, checked_at = now() "
						"WHERE id = :id"), {'a': attempts, 'e': error, 'st': state, 'id': oid})
					if state == 'failed':
						failed.append(oid)
				if failed:
					self._fail(session, job, JOB_FAILED_PERMANENT, 'storage-removal',
						'%d recorded object(s) could not be removed after %d attempts' % (len(failed), self.settings.StorageMaxAttempts))
				elif unknown:
					rounds = self.unknown_rounds[job.id] = self.unknown_rounds.get(job.id, 0) + 1
					if rounds >= UNKNOWN_ROUNDS_TO_FAIL:
						self._fail(session, job, JOB_FAILED_RETRYABLE, 'storage-unknown', 'The store could not be asked about recorded objects')
						self.unknown_rounds.pop(job.id, None)
				else:
					self.unknown_rounds.pop(job.id, None)
				self._renew(session, job)
				session.commit()
		except LostJob:
			self._report_lost(job_id, sent=False)
			raise

	def hold_release_seconds(self, session):
		'''	The hold release time, read each time a hold is evaluated. None when it cannot be read: the hold stays.
		'''
		from ..configuration import read_value, TAKEOVER_HOLD_RELEASE_SECONDS
		try:
			with session.begin_nested():
				return int(read_value(session, TAKEOVER_HOLD_RELEASE_SECONDS))
		except Exception as err:
			logger.error('Hold release time could not be read; holds stay: %s' % err)
			return None

	def finish(self, job_id):
		with self.sessionmaker() as session:
			# The job closes: the projection lock comes before the job's row lock (jobs.lock_visibility)
			lock_visibility(session, [job_patient(session, job_id)])
			job = self._own(session, job_id)
			if job.state != JOB_REMOVED:
				session.commit()
				return
			release = self.hold_release_seconds(session)
			if release is not None:
				released = session.execute(text('''UPDATE sonador_deletion_hold SET released_by = 'time', released_at = now()
					WHERE job_id = :job AND released_at IS NULL AND placed_at <= now() - make_interval(secs => :s)
					RETURNING epoch, step'''), {'job': job.id, 's': release}).fetchall()
				for epoch, step in released:
					logger.error('Deletion job %s: takeover hold on %s released by time; possible late step on %s' % (job.id, epoch, step))
			if session.execute(text('SELECT count(*) FROM sonador_deletion_hold WHERE job_id = :job AND released_at IS NULL'),
					{'job': job.id}).scalar():
				self._renew(session, job)
				session.commit()
				return
			left = session.execute(text("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :job AND owner_level = 3 "
				"AND attachment_type = 1 AND index_state = 'left'"), {'job': job.id}).scalar()
			job.state = JOB_PURGED
			job.owner_epoch = None
			session.flush()
			session.execute(text('UPDATE sonador_deletion_job SET completion_at = now(), ownership_expires_at = NULL WHERE id = :id'), {'id': job.id})
			if left:
				# Instances left by a resolution keep the resource: it is visible again
				unproject_hidden_state(session, job)
			session.commit()
		self.owned.pop(job_id, None)
		if self.runtime.barrier is not None:
			self.runtime.barrier.load()
		logger.warning('Deletion job %s: purged' % job_id)
