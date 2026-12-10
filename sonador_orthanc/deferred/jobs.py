'''	Deletion jobs: matching, activation, admission and acceptance (oak-tree/medical-imaging/orthanc-sonador#62;
	contracts S-1, S-3, S-5, S-8 and S-9 of oak-tree/medical-imaging/imaging-development-env#108).

	Acceptance is one READ COMMITTED transaction. It takes the advisory lock reserved for admissions,
	verifies the guard, checks activation and admission, takes the guard's lock in exclusive mode for
	the patient of each resource (in key order), and writes the job, the hidden state and the scope.
	The scope is recorded by one `INSERT ... SELECT` over the Orthanc index, so it is one snapshot. It
	removes nothing.
'''
import uuid, logging

from sqlalchemy import text, or_

from ..db.deletion import DeletionJob, DeletionSubmission, DeletionSubmissionJob, DeletionHold, DeletionResource, \
	JOB_ACCEPTED, JOB_REMOVING, JOB_PAUSED, JOB_REMOVED, JOB_PURGED, JOB_CANCELLED, JOB_SUPERSEDED, JOB_CONFLICT, \
	JOB_FAILURE_STATES, JOB_CLOSED_STATES, INDEX_PENDING, INDEX_EXECUTING, INDEX_REMOVED, INDEX_ABSENT, INDEX_LEFT, \
	OBJECT_PENDING, OBJECT_FAILED, LEVEL_PATIENT, LEVEL_STUDY, LEVEL_SERIES, LEVEL_INSTANCE, HIDDEN_STATE
from .registry import live_processes

logger = logging.getLogger(__name__)


# Advisory lock keys (two int4 keys). The guard function takes LOCK_GUARD with hashtext(patient).
LOCK_NAMESPACE = 7301
LOCK_ADMISSIONS = 1
LOCK_CLAIMS = 2
LOCK_VISIBILITY = 7303      # with hashtext(patient): the projection of the job record on the cache tables
LOCK_GUARD = 7302

LEVEL_NAMES = {LEVEL_PATIENT: 'Patient', LEVEL_STUDY: 'Study', LEVEL_SERIES: 'Series', LEVEL_INSTANCE: 'Instance'}
LEVEL_ROUTES = {LEVEL_PATIENT: 'patients', LEVEL_STUDY: 'studies', LEVEL_SERIES: 'series', LEVEL_INSTANCE: 'instances'}
ROUTE_LEVELS = {v: k for k, v in LEVEL_ROUTES.items()}

JOB_TYPE = 'DeferredDeletion'
JOBS_URL = '/sonador/deletions'
SUBMISSIONS_URL = '/sonador/deletion-submissions'

# Refusal reasons (S-8)
REASON_ADMISSION = 'admission-limit'
REASON_NOT_ACTIVE = 'not-active'
REASON_OPEN_JOB = 'open-job'
REASON_UNKNOWN = 'unknown-resources'
REASON_FORBIDDEN = 'forbidden-resources'
REASON_NOT_CANCELLABLE = 'not-cancellable'
REASON_CONFLICT_CHANGED = 'conflict-changed'

# How long a refused deferred request should wait before asking again
RETRY_AFTER_SECONDS = 30


class Refusal(Exception):
	'''	A request that is refused with a status and a reason (S-8)
	'''
	def __init__(self, status, reason, message, retry_after=None, **extra):
		super().__init__(message)
		self.status, self.reason, self.message, self.retry_after, self.extra = status, reason, message, retry_after, extra

	def body(self):
		b = {'Message': self.message, 'Reason': self.reason}
		b.update(self.extra)
		return b


def job_path(job_id):
	return '%s/%s' % (JOBS_URL, job_id)


def submission_path(submission_id):
	return '%s/%s' % (SUBMISSIONS_URL, submission_id)


# The index

HIERARCHY_SQL = text('''
	WITH RECURSIVE up AS (
		SELECT internalid, publicid, parentid, resourcetype, 0 AS depth FROM resources WHERE publicid = :publicid
		UNION ALL
		SELECT r.internalid, r.publicid, r.parentid, r.resourcetype, up.depth + 1
		FROM resources r JOIN up ON r.internalid = up.parentid
	)
	SELECT internalid, publicid, resourcetype, depth FROM up ORDER BY depth
''')


class Hierarchy:
	'''	A resource of the index and its ancestors
	'''
	def __init__(self, rows):
		rows = list(rows)
		self.internalid, self.publicid, self.level = rows[0][0], rows[0][1], rows[0][2]
		self.chain = [(r[1], r[2]) for r in rows]          # (publicid, level), the resource first
		by_level = {level: publicid for publicid, level in self.chain}
		self.patient_id = by_level.get(LEVEL_PATIENT)
		self.study_id = by_level.get(LEVEL_STUDY)
		self.series_id = by_level.get(LEVEL_SERIES)

	@property
	def ids(self):
		return [p for p, _ in self.chain]


def hierarchy(session, publicid):
	'''	@returns Hierarchy, or None when the index does not hold the resource
	'''
	rows = session.execute(HIERARCHY_SQL, {'publicid': publicid}).fetchall()
	return Hierarchy(rows) if rows else None


# Open jobs

def open_jobs_query(session):
	return session.query(DeletionJob).filter(DeletionJob.state.notin_(JOB_CLOSED_STATES))


def match_open_job(session, ids):
	'''	The open job on any of these identifiers (a resource and its ancestors), nearest first
	'''
	jobs = {j.resource: j for j in open_jobs_query(session).filter(DeletionJob.resource.in_(list(ids)))}
	for i in ids:
		if i in jobs:
			return jobs[i]
	return None


def match_recorded_job(session, publicid):
	'''	The open job that recorded this patient, study or series as one it removes. Used for a
		resource the index no longer holds: its job may still be confirming objects or held.
	'''
	recorded = session.query(DeletionResource.job_id).filter(DeletionResource.publicid == publicid)
	return open_jobs_query(session).filter(or_(DeletionJob.resource == publicid, DeletionJob.id.in_(recorded))) \
		.order_by(DeletionJob.created_at).first()


def resolve(session, publicid):
	'''	A resource and the open job that covers it, in the order of S-1: the job is matched first,
		from the index when it holds the resource and from the job record when it does not.

		@returns (Hierarchy or None, DeletionJob or None)
	'''
	h = hierarchy(session, publicid)
	job = match_open_job(session, h.ids) if h is not None else match_recorded_job(session, publicid)
	return h, job


def excluded_job(session, publicid):
	'''	The open job that excludes this resource (on it or on an ancestor), from the job record (AR-1)
	'''
	return resolve(session, publicid)[1]


def descendant_jobs(session, level, publicid, states=None, lock=False):
	'''	Open jobs on resources under this one. With `lock`, the rows are locked in key order and
		read again after the lock is granted, so their state is the committed one.
	'''
	column = {LEVEL_PATIENT: DeletionJob.patient_id, LEVEL_STUDY: DeletionJob.study_id, LEVEL_SERIES: DeletionJob.series_id}.get(level)
	if column is None:
		return []
	q = open_jobs_query(session).filter(column == publicid, DeletionJob.resource != publicid)
	if states is not None:
		q = q.filter(DeletionJob.state.in_(list(states)))
	if lock:
		q = q.order_by(DeletionJob.id).with_for_update()
	return q.populate_existing().all()


# Activation (S-9)

def activation_reason(session, runtime, guard_check):
	'''	None when every condition holds, otherwise the reason a deferred request is refused
	'''
	if not runtime.settings.Enable:
		return 'deferred deletion is not enabled on this process'
	ok, why = guard_check(session)
	if not ok:
		return 'guard: %s' % why
	processes = live_processes(session)
	if not processes:
		return 'no process has a current heartbeat'
	if not runtime.storage.active:
		return 'storage provider of this process is not active: %s' % runtime.storage.reason
	identity = runtime.storage.identity
	for p in processes:
		if not p['refusal_active']:
			return 'refusal of ingest is not active on %s' % p['hostname']
		if not p['provider_active']:
			return 'storage provider is not active on %s: %s' % (p['hostname'], p['provider_reason'])
		if p['storage_identity'] != identity:
			return 'processes do not agree on the storage identity (%s)' % p['hostname']
		if (p['transaction_mode'] or 'ReadCommitted') != 'ReadCommitted':
			return 'transaction mode of %s is %s' % (p['hostname'], p['transaction_mode'])
		if p['version'] != runtime.registry.version:
			return 'version of %s is %s' % (p['hostname'], p['version'])
	if not any(p['worker'] for p in processes):
		return 'no process runs the worker'
	return None


# Admission (S-1)

ADMISSION_SQL = text('''
	SELECT count(*) AS open_jobs,
		coalesce(EXTRACT(EPOCH FROM now() - min(created_at)), 0) AS oldest_age
	FROM sonador_deletion_job WHERE state NOT IN ('purged', 'cancelled', 'superseded')
''')
PENDING_OBJECTS_SQL = text('''
	SELECT count(*) FROM sonador_deletion_object o JOIN sonador_deletion_job j ON j.id = o.job_id
	WHERE j.state NOT IN ('purged', 'cancelled', 'superseded') AND o.object_state = 'pending'
''')


def admission_reason(session, settings, new_jobs):
	r = session.execute(ADMISSION_SQL).first()
	if r.open_jobs + new_jobs > settings.MaxOpenJobs:
		return 'open jobs (%d) and the jobs of this request (%d) exceed MaxOpenJobs (%d)' % (r.open_jobs, new_jobs, settings.MaxOpenJobs)
	if r.open_jobs and float(r.oldest_age) > settings.MaxJobAgeSeconds:
		return 'the oldest open job is older than MaxJobAgeSeconds (%d)' % settings.MaxJobAgeSeconds
	pending = session.execute(PENDING_OBJECTS_SQL).scalar()
	if pending > settings.MaxPendingObjects:
		return 'objects awaiting confirmation (%d) exceed MaxPendingObjects (%d)' % (pending, settings.MaxPendingObjects)
	return None


# Scope (S-3, S-4): one statement, one snapshot

SCOPE_SQL = text('''
	WITH RECURSIVE down AS (
		SELECT internalid, publicid, resourcetype FROM resources WHERE internalid = :root
		UNION ALL
		SELECT c.internalid, c.publicid, c.resourcetype FROM resources c JOIN down d ON c.parentid = d.internalid
	),
	up AS (
		SELECT p.internalid, p.publicid, p.resourcetype, p.parentid
		FROM resources p JOIN resources r ON r.parentid = p.internalid
		WHERE r.internalid = :root AND (SELECT count(*) FROM resources s WHERE s.parentid = p.internalid) = 1
		UNION ALL
		SELECT p.internalid, p.publicid, p.resourcetype, p.parentid
		FROM resources p JOIN up ON up.parentid = p.internalid
		WHERE (SELECT count(*) FROM resources s WHERE s.parentid = p.internalid) = 1
	),
	owners AS (
		SELECT internalid, publicid, resourcetype FROM down
		UNION ALL
		SELECT internalid, publicid, resourcetype FROM up
	),
	recorded AS (
		INSERT INTO sonador_deletion_resource (job_id, publicid, level)
		SELECT :job, publicid, resourcetype FROM owners WHERE resourcetype < 3
	)
	INSERT INTO sonador_deletion_object (job_id, owner_internalid, owner_publicid, owner_level, attachment_uuid,
		attachment_type, index_state, object_state, attempts)
	SELECT :job, o.internalid, o.publicid, o.resourcetype, a.uuid, a.filetype,
		CASE WHEN o.resourcetype = 3 AND a.filetype = 1 THEN 'pending' ELSE 'n/a' END, 'pending', 0
	FROM owners o JOIN attachedfiles a ON a.id = o.internalid
	WHERE NOT EXISTS (
		SELECT 1 FROM sonador_deletion_object x JOIN sonador_deletion_job j ON j.id = x.job_id
		WHERE x.attachment_uuid = a.uuid AND j.id <> :job AND j.state NOT IN ('purged', 'cancelled', 'superseded')
	)
''')

HIDE_SQL = {
	LEVEL_PATIENT: [
		text('UPDATE sonador_cache_patient SET state = :state WHERE uid = :id'),
		text('UPDATE sonador_cache_study SET state = :state WHERE parent_id = :id'),
		text('UPDATE sonador_cache_series SET state = :state WHERE parent_id IN (SELECT uid FROM sonador_cache_study WHERE parent_id = :id)'),
	],
	LEVEL_STUDY: [
		text('UPDATE sonador_cache_study SET state = :state WHERE uid = :id'),
		text('UPDATE sonador_cache_series SET state = :state WHERE parent_id = :id'),
	],
	LEVEL_SERIES: [
		text('UPDATE sonador_cache_series SET state = :state WHERE uid = :id'),
	],
}


def project_hidden_state(session, level, publicid, state=HIDDEN_STATE):
	'''	The projection of the job record on the cache tables, for list queries (AR-1)
	'''
	for statement in HIDE_SQL.get(level, ()):
		session.execute(statement, {'state': state, 'id': publicid})


def ancestor_jobs(session, job):
	'''	Open jobs, other than this one, on a resource above this job's resource
	'''
	ids = [i for i in (job.patient_id, job.study_id, job.series_id) if i and i != job.resource]
	if not ids:
		return []
	return open_jobs_query(session).filter(DeletionJob.resource.in_(ids), DeletionJob.id != job.id).populate_existing().all()


def lock_visibility(session, patient_ids):
	'''	The lock on the projection of each patient's jobs, exclusive, in key order. Every transaction
		that changes the projection takes it before it locks any job row: admission, cancellation and
		finish. Each then reads the other jobs of the patient as committed, so that a closure and an
		admission or another closure cannot each act on the other's earlier state.
	'''
	for pid in sorted(set(p for p in patient_ids if p), key=lambda p: session.execute(text('SELECT hashtext(:p)'), {'p': p}).scalar()):
		session.execute(text('SELECT pg_advisory_xact_lock(:ns, hashtext(:p))'), {'ns': LOCK_VISIBILITY, 'p': pid})


def job_patient(session, job_id):
	'''	The patient of a job, read without locking its row
	'''
	return session.execute(text('SELECT patient_id FROM sonador_deletion_job WHERE id = :id'), {'id': job_id}).scalar()


def unproject_hidden_state(session, job):
	'''	Make a closed job's resource visible again in list queries, except what another open job
		still hides: the projection is recomputed from the open jobs that remain. An open job above
		this one hides the whole subtree, so nothing is cleared; open jobs under it are hidden again.
	'''
	if ancestor_jobs(session, job):
		return
	project_hidden_state(session, job.level, job.resource, state=None)
	for d in descendant_jobs(session, job.level, job.resource):
		project_hidden_state(session, d.level, d.resource)


def lock_patients(session, patient_ids):
	'''	The guard's lock, exclusive, for each patient, in key order (S-3)
	'''
	for pid in sorted(set(patient_ids), key=lambda p: session.execute(text('SELECT hashtext(:p)'), {'p': p}).scalar()):
		session.execute(text('SELECT pg_advisory_xact_lock(:ns, hashtext(:p))'), {'ns': LOCK_GUARD, 'p': pid})


def accept(session, runtime, targets, requester=None, priority=0, guard_check=None, lock_timeout_ms=5000,
		submission=False):
	'''	Accept deferred deletion of `targets` (Orthanc identifiers) in one transaction.

		@returns (results, submission_id): results is a list of (target, job, created) in the order
			of `targets`, with repeated identifiers collapsed and a target whose ancestor is listed dropped
		@raises Refusal
	'''
	session.execute(text("SET LOCAL lock_timeout = '%dms'" % int(lock_timeout_ms)))
	session.execute(text('SELECT pg_advisory_xact_lock(:ns, :k)'), {'ns': LOCK_NAMESPACE, 'k': LOCK_ADMISSIONS})

	# Resolve every identifier before anything is written. An open job on the resource or an
	# ancestor is matched first (S-1, S-5), so that a repeated request returns its job after the index
	# rows are gone.
	resolved, unknown = [], []
	for t in targets:
		h, existing = resolve(session, t)
		if (h is not None and h.level == LEVEL_INSTANCE) or (h is None and existing is None):
			unknown.append(t)
		else:
			resolved.append((t, h, existing))
	if unknown:
		raise Refusal(404, REASON_UNKNOWN, 'Unknown resources', Resources=unknown)

	# Before any job row is locked (see lock_visibility); the resolution above reads without locks
	lock_visibility(session, [h.patient_id if h is not None else existing.patient_id for _, h, existing in resolved])

	listed = {t for t, _, _ in resolved}
	kept, seen = [], set()
	for t, h, existing in resolved:
		if t in seen or (h is not None and any(a in listed for a in h.ids[1:])):
			continue
		seen.add(t)
		kept.append((t, h, existing))

	results, new = [], []
	for t, h, existing in kept:
		if existing is not None:
			results.append([t, existing, False])
		else:
			results.append([t, None, True])
			new.append((t, h))

	if new:
		reason = activation_reason(session, runtime, guard_check)
		if reason:
			raise Refusal(503, REASON_NOT_ACTIVE, 'Deferred deletion is not active: %s' % reason, retry_after=RETRY_AFTER_SECONDS)
		reason = admission_reason(session, runtime.settings, len(new))
		if reason:
			raise Refusal(503, REASON_ADMISSION, 'Admission limit: %s' % reason, retry_after=RETRY_AFTER_SECONDS)

		lock_patients(session, [h.patient_id for _, h in new])
		created = {}
		for t, h in new:
			job = DeletionJob(id=str(uuid.uuid4()), level=h.level, resource=h.publicid, patient_id=h.patient_id,
				study_id=h.study_id, series_id=h.series_id, state=JOB_ACCEPTED, priority=int(priority or 0),
				requester=requester, storage_identity=runtime.storage.identity, generation=0, step_size=1, overruns=0,
				retry_count=0, pause_requested=False, conflict_revision=0)
			session.add(job)
			session.flush()
			# Only a descendant with no destructive work yet is superseded. Its row is locked and read
			# again: a claim commits `removing` under the same row lock, and then this job waits for it.
			for d in descendant_jobs(session, h.level, h.publicid, states=(JOB_ACCEPTED,), lock=True):
				d.state = JOB_SUPERSEDED
				d.superseded_by = job.id
			session.flush()
			session.execute(SCOPE_SQL, {'root': h.internalid, 'job': job.id})
			project_hidden_state(session, h.level, h.publicid)
			created[t] = job
		for r in results:
			if r[1] is None:
				r[1] = created[r[0]]

	submission_id = None
	if submission:
		submission_id = str(uuid.uuid4())
		session.add(DeletionSubmission(id=submission_id, requester=requester))
		session.flush()
		linked = []
		for _, job, _ in results:
			if job.id not in linked:
				linked.append(job.id)
		for i, job_id in enumerate(linked):
			session.add(DeletionSubmissionJob(submission_id=submission_id, job_id=job_id, path=job_path(job_id), position=i))
	session.flush()
	return [tuple(r) for r in results], submission_id


# Reading jobs (S-8)

COUNTS_SQL = text('''
	SELECT
		count(*) FILTER (WHERE owner_level = 3 AND attachment_type = 1 AND index_state IN ('index-removed', 'absent')) AS removed,
		count(*) FILTER (WHERE owner_level = 3 AND attachment_type = 1 AND index_state IN ('pending', 'executing', 'replaced')) AS remaining,
		count(*) FILTER (WHERE owner_level = 3 AND attachment_type = 1 AND index_state = 'left') AS left_,
		count(*) AS recorded,
		count(*) FILTER (WHERE object_state = 'pending') AS pending,
		count(*) FILTER (WHERE object_state = 'failed') AS failed
	FROM sonador_deletion_object WHERE job_id = :job
''')


def effective_job(session, job):
	seen = set()
	while job is not None and job.superseded_by and job.id not in seen:
		seen.add(job.id)
		job = session.get(DeletionJob, job.superseded_by)
	return job


def waiting_reason(session, job, runtime, guard_check, processes=None):
	'''	Why an open job is not being worked, worked out when the job is read (S-8 `Waiting`)
	'''
	if job.state in JOB_CLOSED_STATES or job.state in (JOB_PAUSED, JOB_CONFLICT) + JOB_FAILURE_STATES:
		return ''
	ok, _ = guard_check(session) if guard_check else (True, None)
	if not ok:
		return 'guard'
	processes = processes if processes is not None else live_processes(session)
	workers = [p for p in processes if p['worker']]
	if not workers:
		return 'no-worker'
	# The bound store is judged by the workers configured for it: another store's activity is not its reason
	bound = [p for p in workers if p['storage_identity'] == job.storage_identity]
	if not bound:
		return 'storage-identity'
	if not any(p['provider_active'] for p in bound):
		return 'storage-inactive'
	return ''


def hold_json(h):
	return {'Epoch': h.epoch, 'PlacedAt': h.placed_at.isoformat() if h.placed_at else None, 'Step': h.step or [],
		'LateStep': h.late_step, 'ReleasedBy': h.released_by or '', 'ReleasedAt': h.released_at.isoformat() if h.released_at else None}


def storage_json(session, digest, runtime):
	from ..db.deferred import StorageIdentity
	row = session.get(StorageIdentity, digest)
	f = row.fields if row is not None else {}
	naming = f.get('Naming') or {}
	retention = runtime.storage.retention if (runtime is not None and runtime.storage.identity == digest) else \
		{'Kind': 'unknown', 'Seconds': None, 'Reason': 'not-this-store'}
	return {'Identity': digest, 'Provider': f.get('Backend'), 'StoragePlugin': f.get('StoragePlugin'), 'Bucket': f.get('Bucket'),
		'RootPath': naming.get('RootPath', ''), 'Naming': naming, 'Retention': retention}


def job_json(session, job, runtime=None, guard_check=None, processes=None):
	c = session.execute(COUNTS_SQL, {'job': job.id}).first()
	holds = session.query(DeletionHold).filter(DeletionHold.job_id == job.id).order_by(DeletionHold.id).all()
	return {
		'ID': job.id,
		'Path': job_path(job.id),
		'Type': JOB_TYPE,
		'State': job.state,
		'FailedFrom': job.failed_from,
		'Level': LEVEL_NAMES.get(job.level),
		'Resource': job.resource,
		'Priority': job.priority,
		'CreationTime': job.created_at.isoformat() if job.created_at else None,
		'CompletionTime': job.completion_at.isoformat() if job.completion_at else None,
		'InstancesRemoved': c.removed,
		'InstancesRemaining': c.remaining,
		'InstancesLeft': c.left_,
		'ObjectsRecorded': c.recorded,
		'ObjectsPending': c.pending,
		'ObjectsFailed': c.failed,
		'ErrorDescription': job.error,
		'Reason': job.reason,
		'Requester': job.requester,
		'SupersededBy': job.superseded_by,
		'Conflict': job.conflict,
		'Holds': [hold_json(h) for h in holds],
		'Storage': storage_json(session, job.storage_identity, runtime),
		'Waiting': waiting_reason(session, job, runtime, guard_check, processes) if runtime is not None else '',
	}


def submission_json(session, submission_id, runtime=None, guard_check=None):
	sub = session.get(DeletionSubmission, submission_id)
	if sub is None:
		return None
	links = session.query(DeletionSubmissionJob).filter(DeletionSubmissionJob.submission_id == submission_id) \
		.order_by(DeletionSubmissionJob.position).all()
	jobs, effective_states = [], []
	for link in links:
		job = session.get(DeletionJob, link.job_id)
		eff = effective_job(session, job)
		jobs.append({'ID': job.id, 'Path': job_path(job.id), 'State': job.state, 'EffectiveJob': eff.id if eff is not None else None})
		effective_states.append(eff.state if eff is not None else job.state)
	closed = all(s in (JOB_PURGED, JOB_CANCELLED) for s in effective_states)
	counts = {}
	for s in effective_states:
		counts[s] = counts.get(s, 0) + 1
	outcome = None
	if closed:
		outcome = JOB_PURGED if all(s == JOB_PURGED for s in effective_states) else \
			JOB_CANCELLED if all(s == JOB_CANCELLED for s in effective_states) else 'mixed'
	return {
		'ID': sub.id,
		'Path': submission_path(sub.id),
		'State': 'closed' if closed else 'open',
		'Outcome': outcome,
		'Jobs': jobs,
		'Counts': counts,
		'NeedsAttention': (not closed) and any(s in JOB_FAILURE_STATES + (JOB_CONFLICT, JOB_PAUSED) for s in effective_states),
	}
