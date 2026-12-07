'''	Storage reconciliation (oak-tree/medical-imaging/orthanc-sonador#68; contracts S-7, S-8 and S-12 of
	oak-tree/medical-imaging/imaging-development-env#108).

	A run lists the store through the storage provider and sorts every object it finds: an object
	whose name stands for an attachment the index holds is counted; one that the index does not hold
	is a candidate when it is older than the run's minimum age and protected otherwise; one whose name
	does not stand for an attachment is foreign. Removal is asked for separately, acts on the
	candidates of a complete run only, and checks each object again just before it is removed.

	* A run is bound to the storage identity of the process that starts it. Only a worker whose own
	  provider has that identity works on it, and a run whose identity no live worker has is stopped.
	* Every write to a run and its objects is conditional on the generation of the worker that holds
	  it. A worker that has lost the run writes nothing more.
	* No transaction is held across a request to the store.
'''
import datetime, logging, threading, time, uuid

from sqlalchemy import text, insert
from sqlalchemy.exc import IntegrityError

from ..db.deferred import StorageIdentity
from ..db.reconcile import ReconcileRun, ReconcileObject, RUN_RUNNING, RUN_COMPLETE, RUN_REMOVING, RUN_FINISHED, \
	RUN_STOPPED, RUN_UNFINISHED_STATES, LIST_CANDIDATES, LIST_PROTECTED, LIST_FOREIGN, LISTS, OUTCOME_REMOVED, \
	OUTCOME_ABSENT, OUTCOME_SKIPPED, OUTCOME_FAILED
from ..deferred.jobs import Refusal
from ..deferred.registry import live_processes
from .base import STATE_PRESENT, STATE_ABSENT

logger = logging.getLogger(__name__)


RECONCILE_URL = '/sonador/storage/reconcile'

REASON_STORAGE_INACTIVE = 'storage-inactive'
REASON_STORAGE_MISMATCH = 'storage-mismatch'
REASON_RUN_UNFINISHED = 'run-unfinished'
REASON_REMOVAL_REQUESTED = 'removal-requested'
REASON_AGE_TOO_LOW = 'age-too-low'
REASON_STATEMENT_REQUIRED = 'statement-required'
REASON_NOT_COMPLETE = 'not-complete'
REASON_INVALID_BODY = 'invalid-body'
REASON_UNKNOWN_RUN = 'unknown-run'

STOP_STORAGE_IDENTITY = 'storage-identity'
STOP_FAILED_BATCHES = 'failed-batches'

CAPABILITY = 'reconcile'
LIST_PAGE_SIZE = 1000
REMOVE_BATCH_SIZE = 100
FAILED_BATCHES_TO_STOP = 3
PAGE_LIMIT_MAX = 1000
UNSERVED_CHECK_SECONDS = 5

LIMITS = (
	'Objects orphaned before storage reconciliation was deployed cannot be told apart from objects orphaned '
		'later; every unreferenced object is listed.',
	'An object written again under its name between the final check and its removal request is not protected; '
		'that window is one removal batch long. An upload whose object is older than the minimum age and is not '
		'yet recorded in the index is not protected either.',
	'Removal requires the statement that the bucket serves one Orthanc database: objects written by another '
		'database cannot be told apart from orphans.',
)

SKIP_IN_INDEX = 'in-index'
SKIP_TOO_YOUNG = 'too-young'
SKIP_NO_TIME = 'no-modification-time'


def run_path(run_id):
	return '%s/%s' % (RECONCILE_URL, run_id)


def _iso(value):
	return value.isoformat() if value else None


def _age(value, name):
	'''	A minimum age from a request body: an integer of seconds, or None when absent
	'''
	if value is None:
		return None
	if isinstance(value, bool) or not isinstance(value, int) or value < 0:
		raise Refusal(400, REASON_INVALID_BODY, '%s must be a whole number of seconds.' % name)
	return value


def _body(body, allowed):
	if body is None:
		return {}
	if not isinstance(body, dict):
		raise Refusal(400, REASON_INVALID_BODY, 'The body must be a JSON object.')
	unknown = sorted(set(body) - set(allowed))
	if unknown:
		raise Refusal(400, REASON_INVALID_BODY, 'Unknown field(s): %s. Removal acts on the stored candidates of the '
			'run only, and takes no object names.' % ', '.join(unknown))
	return body


# Agreement of the instances (S-12)

def agreement_reason(session, identity):
	'''	None when every process with a current heartbeat reports its provider active with `identity`
	'''
	processes = live_processes(session)
	if not processes:
		return 'no process has a current heartbeat'
	for p in processes:
		if not p['provider_active']:
			return 'the storage provider is not active on %s: %s' % (p['hostname'], p['provider_reason'])
		if p['storage_identity'] != identity:
			return '%s is configured for another store' % p['hostname']
	return None


def unfinished_run(session, exclude=None):
	q = session.query(ReconcileRun).filter(ReconcileRun.state.in_(RUN_UNFINISHED_STATES))
	if exclude is not None:
		q = q.filter(ReconcileRun.id != exclude)
	return q.first()


def _unfinished_refusal(other):
	return Refusal(409, REASON_RUN_UNFINISHED, 'Reconciliation run %s is %s.' % (other.id, other.state),
		ID=other.id, Path=run_path(other.id))


def _require_active(runtime):
	storage = runtime.storage
	if not storage.active:
		raise Refusal(503, REASON_STORAGE_INACTIVE, 'The storage provider of this process is not active: %s' % storage.reason)


def _require_agreement(session, identity):
	reason = agreement_reason(session, identity)
	if reason is not None:
		raise Refusal(409, REASON_STORAGE_MISMATCH, 'The instances do not agree on the store: %s.' % reason)


# Routes (S-8)

def start(session, runtime, body=None, requester=None):
	'''	Start a run bound to the store of this process. Removes nothing.

		@returns ReconcileRun
		@raises Refusal
	'''
	body = _body(body, ('MinimumAgeSeconds',))
	configured = runtime.storage.settings['ReconcileMinimumAgeSeconds']
	age = _age(body.get('MinimumAgeSeconds'), 'MinimumAgeSeconds')
	if age is not None and age < configured:
		raise Refusal(400, REASON_AGE_TOO_LOW, 'MinimumAgeSeconds is below the configured minimum (%d).' % configured)
	_require_active(runtime)
	identity = runtime.storage.identity
	_require_agreement(session, identity)
	other = unfinished_run(session)
	if other is not None:
		raise _unfinished_refusal(other)

	run = ReconcileRun(id=str(uuid.uuid4()), state=RUN_RUNNING, storage_identity=identity, retention=runtime.storage.retention,
		minimum_age_seconds=age if age is not None else configured, requester=requester, generation=0, failed_batches=0,
		referenced=0, candidates=0, protected=0, foreign=0)
	session.add(run)
	try:
		session.flush()
	except IntegrityError:
		# Two starts at the same instant: the partial unique index keeps one
		session.rollback()
		other = unfinished_run(session)
		if other is not None:
			raise _unfinished_refusal(other)
		raise
	return run


def _removal_json(run):
	return {'RequestedAt': _iso(run.removal_requested_at), 'MinimumAgeSeconds': run.removal_minimum_age_seconds,
		'Requester': run.removal_requester}


def request_removal(session, runtime, run_id, body=None, requester=None):
	'''	Record the removal of a complete run's candidates. One transaction that locks the run: the first
		request decides, the same request again changes nothing, and another age is refused.

		@returns ReconcileRun
		@raises Refusal
	'''
	body = _body(body, ('SingleDatabase', 'MinimumAgeSeconds'))
	if body.get('SingleDatabase') is not True:
		raise Refusal(400, REASON_STATEMENT_REQUIRED, 'Removal requires "SingleDatabase": true, the statement that the '
			'bucket serves one Orthanc database.')
	asked = _age(body.get('MinimumAgeSeconds'), 'MinimumAgeSeconds')

	run = session.query(ReconcileRun).filter(ReconcileRun.id == run_id).with_for_update().populate_existing().first()
	if run is None:
		raise Refusal(404, REASON_UNKNOWN_RUN, 'Reconciliation run %s does not exist.' % run_id)
	if asked is not None and asked < run.minimum_age_seconds:
		raise Refusal(400, REASON_AGE_TOO_LOW, 'MinimumAgeSeconds is below the run\'s (%d).' % run.minimum_age_seconds)
	effective = max(run.minimum_age_seconds, asked or 0)

	if run.removal_requested_at is not None:
		if run.removal_minimum_age_seconds == effective:
			return run
		raise Refusal(409, REASON_REMOVAL_REQUESTED, 'Removal of this run was already requested with another minimum age.',
			Removal=_removal_json(run))
	if run.state != RUN_COMPLETE:
		raise Refusal(409, REASON_NOT_COMPLETE, 'Reconciliation run %s is %s; removal needs a complete run.' % (run.id, run.state))
	_require_active(runtime)
	_require_agreement(session, run.storage_identity)
	other = unfinished_run(session, exclude=run.id)
	if other is not None:
		raise _unfinished_refusal(other)

	run.state = RUN_REMOVING
	run.removal_requester = requester
	run.removal_minimum_age_seconds = effective
	run.removal_single_database = True
	run.owner_epoch = None
	run.ownership_expires_at = None
	run.failed_batches = 0
	_flush_unfinished(session, run.id)
	session.execute(text('UPDATE sonador_storage_reconcile SET removal_requested_at = now() WHERE id = :id'), {'id': run.id})
	session.refresh(run)
	return run


def resume(session, runtime, run_id):
	'''	Return a stopped run to the state it left. A run that is not stopped is returned unchanged.

		@returns ReconcileRun
		@raises Refusal
	'''
	run = session.query(ReconcileRun).filter(ReconcileRun.id == run_id).with_for_update().populate_existing().first()
	if run is None:
		raise Refusal(404, REASON_UNKNOWN_RUN, 'Reconciliation run %s does not exist.' % run_id)
	if run.state != RUN_STOPPED:
		return run
	_require_agreement(session, run.storage_identity)
	other = unfinished_run(session, exclude=run.id)
	if other is not None:
		raise _unfinished_refusal(other)
	run.state = run.stopped_from or RUN_RUNNING
	run.stopped_from = None
	run.error = None
	run.failed_batches = 0
	run.owner_epoch = None
	run.ownership_expires_at = None
	_flush_unfinished(session, run.id)
	return run


def _flush_unfinished(session, run_id):
	'''	Flush a run becoming unfinished. A run that became unfinished at the same instant wins through
		the partial unique index, and this one is refused.
	'''
	try:
		session.flush()
	except IntegrityError:
		session.rollback()
		other = unfinished_run(session, exclude=run_id)
		if other is not None:
			raise _unfinished_refusal(other)
		raise


# The report (S-8)

OUTCOMES_SQL = text('''
	SELECT outcome, count(*) FROM sonador_storage_reconcile_object
	WHERE run_id = :id AND list = 'candidates' GROUP BY outcome
''')


def storage_json(session, run):
	row = session.get(StorageIdentity, run.storage_identity)
	f = row.fields if row is not None else {}
	naming = f.get('Naming') or {}
	return {'Identity': run.storage_identity, 'Provider': f.get('Backend'), 'StoragePlugin': f.get('StoragePlugin'),
		'Bucket': f.get('Bucket'), 'RootPath': naming.get('RootPath', ''), 'Naming': naming,
		'Retention': run.retention or {'Kind': 'unknown', 'Seconds': None}}


def run_json(session, run):
	removal = None
	if run.removal_requested_at is not None:
		counts = {k: v for k, v in session.execute(OUTCOMES_SQL, {'id': run.id})}
		removal = dict(_removal_json(run), Outcomes={
			'Removed': counts.get(OUTCOME_REMOVED, 0), 'Absent': counts.get(OUTCOME_ABSENT, 0),
			'Skipped': counts.get(OUTCOME_SKIPPED, 0), 'Failed': counts.get(OUTCOME_FAILED, 0),
			'Pending': counts.get(None, 0)})
	return {
		'ID': run.id,
		'Path': run_path(run.id),
		'State': run.state,
		'StoppedFrom': run.stopped_from,
		'Error': run.error,
		'Storage': storage_json(session, run),
		'MinimumAgeSeconds': run.minimum_age_seconds,
		'CreatedAt': _iso(run.created_at),
		'CompletedAt': _iso(run.completed_at),
		'FinishedAt': _iso(run.finished_at),
		'Requester': run.requester,
		'Counts': {'Referenced': run.referenced, 'Candidates': run.candidates, 'Protected': run.protected, 'Foreign': run.foreign},
		'Removal': removal,
		'Limits': list(LIMITS),
	}


PAGE_SQL = text('''
	SELECT name, attachment_uuid, size, last_modified, outcome, error FROM sonador_storage_reconcile_object
	WHERE run_id = :id AND list = :list AND (CAST(:since AS text) IS NULL OR name > CAST(:since AS text) COLLATE "C")
	ORDER BY name COLLATE "C" LIMIT :n
''')


def list_json(session, run, list_name, since=None, limit=None):
	'''	One page of a list, in name order after `since`. While the run is still listing, a list can
		grow at its end and `End` is false; once listing is complete, the last page has `End` true.
	'''
	if list_name not in LISTS:
		raise Refusal(400, 'invalid-list', 'list must be one of %s.' % ', '.join(LISTS))
	try:
		limit = int(limit) if limit not in (None, '') else PAGE_LIMIT_MAX
	except (TypeError, ValueError):
		raise Refusal(400, 'invalid-limit', 'limit must be a number.')
	limit = max(1, min(limit, PAGE_LIMIT_MAX))
	rows = session.execute(PAGE_SQL, {'id': run.id, 'list': list_name, 'since': since or None, 'n': limit + 1}).fetchall()
	more = len(rows) > limit
	rows = rows[:limit]
	end = run.completed_at is not None and not more
	items = []
	for r in rows:
		item = {'Name': r.name, 'Attachment': r.attachment_uuid, 'Size': r.size, 'LastModified': _iso(r.last_modified),
			'Outcome': r.outcome}
		if r.outcome == OUTCOME_FAILED:
			item['Error'] = r.error
		items.append(item)
	return {'List': list_name, 'Items': items, 'Next': None if end else (rows[-1].name if rows else (since or None)), 'End': end}


# The worker

CLAIM_SQL = text('''
	SELECT id FROM sonador_storage_reconcile
	WHERE state IN ('running', 'removing') AND storage_identity = :identity
		AND (owner_epoch IS NULL OR ownership_expires_at IS NULL OR ownership_expires_at <= now())
	ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED
''')

RENEW_SQL = text('''
	UPDATE sonador_storage_reconcile SET ownership_expires_at = now() + make_interval(secs => :s)
	WHERE id = :id AND generation = :g
''')

HELD_SQL = text('SELECT DISTINCT uuid FROM attachedfiles WHERE uuid = ANY(:uuids)')

NEXT_CANDIDATES_SQL = text('''
	SELECT name, attachment_uuid FROM sonador_storage_reconcile_object
	WHERE run_id = :id AND list = 'candidates' AND outcome IS NULL
	ORDER BY name COLLATE "C" LIMIT :n
''')

OUTCOME_SQL = text('''
	UPDATE sonador_storage_reconcile_object SET outcome = :outcome, error = :error
	WHERE run_id = :id AND name = :name AND outcome IS NULL
''')


class LostRun(Exception):
	'''	The generation the worker holds is no longer the run's
	'''


class ReconcileWorker:
	'''	Works on the run bound to the storage identity of this process: listing batches while it is
		`running`, removal batches while it is `removing` (AR-2, AR-3). Started with the deletion
		worker, on the processes that run it (AR-6).
	'''
	def __init__(self, runtime, ownership_seconds=None):
		self.runtime = runtime
		self.sessionmaker = runtime.sessionmaker
		self.epoch = runtime.registry.epoch
		self.ownership_seconds = ownership_seconds or runtime.settings.OwnershipSeconds
		self.owned = None          # (run id, generation)
		self.stopping = False
		self.busy = threading.Lock()
		self.unserved_checked_at = None

	def interval(self):
		return 0.2 if self.owned else 5.0

	@property
	def provider(self):
		return self.runtime.storage.provider

	def run_once(self):
		with self.busy:
			if self.stopping:
				return
			now = time.monotonic()
			if self.unserved_checked_at is None or now - self.unserved_checked_at >= UNSERVED_CHECK_SECONDS:
				self.unserved_checked_at = now
				self.stop_unserved()
			if self.owned is None:
				self.claim()
			if self.owned is None:
				return
			try:
				self.work()
			except LostRun:
				logger.warning('Reconciliation run %s: lost to another worker' % self.owned[0])
				self.owned = None

	def stop(self):
		'''	A clean stop releases the run this worker holds, so another worker can claim it at once
		'''
		self.stopping = True
		if not self.busy.acquire(blocking=False):
			return False
		try:
			if self.owned is not None:
				run_id, generation = self.owned
				with self.sessionmaker() as session:
					session.execute(text('''UPDATE sonador_storage_reconcile SET owner_epoch = NULL, ownership_expires_at = NULL
						WHERE id = :id AND generation = :g AND owner_epoch = :epoch'''), {'id': run_id, 'g': generation, 'epoch': self.epoch})
					session.commit()
				self.owned = None
		finally:
			self.busy.release()
		return True

	# Claim (S-2, S-12)

	def stop_unserved(self):
		'''	Stop an unfinished run whose storage identity no live worker has (FR-12). Its generation is
			advanced, so a former holder whose heartbeat has lapsed writes nothing more.
		'''
		with self.sessionmaker() as session:
			runs = session.query(ReconcileRun).filter(ReconcileRun.state.in_(RUN_UNFINISHED_STATES)).with_for_update(skip_locked=True).all()
			if not runs:
				session.commit()
				return
			served = {p['storage_identity'] for p in live_processes(session)
				if p['provider_active'] and (p['capabilities'] or {}).get(CAPABILITY)}
			for run in runs:
				if run.storage_identity in served:
					continue
				run.stopped_from = run.state
				run.state = RUN_STOPPED
				run.error = '%s: no live worker is configured for the store this run is bound to' % STOP_STORAGE_IDENTITY
				run.generation = (run.generation or 0) + 1
				run.owner_epoch = None
				run.ownership_expires_at = None
				logger.error('Reconciliation run %s stopped: no live worker has its storage identity %s' % (run.id, run.storage_identity))
			session.commit()

	def claim(self):
		storage = self.runtime.storage
		if not storage.active or storage.identity is None:
			return None
		with self.sessionmaker() as session:
			row = session.execute(CLAIM_SQL, {'identity': storage.identity}).first()
			if row is None:
				session.commit()
				return None
			run = session.get(ReconcileRun, row[0])
			if run.owner_epoch is not None and run.owner_epoch != self.epoch:
				logger.warning('Reconciliation run %s taken over from %s' % (run.id, run.owner_epoch))
			run.generation = (run.generation or 0) + 1
			run.owner_epoch = self.epoch
			session.flush()
			session.execute(RENEW_SQL, {'s': self.ownership_seconds, 'id': run.id, 'g': run.generation})
			self.owned = (run.id, run.generation)
			session.commit()
		return self.owned[0]

	def _own(self, session, lock=True):
		run_id, generation = self.owned
		q = session.query(ReconcileRun).filter(ReconcileRun.id == run_id)
		run = (q.with_for_update() if lock else q).populate_existing().first()
		if run is None or run.generation != generation or run.owner_epoch != self.epoch:
			raise LostRun(run_id)
		return run

	def _release(self, session, run):
		run.owner_epoch = None
		run.ownership_expires_at = None
		self.owned = None

	def _batch_failed(self, error):
		'''	A batch that made no progress. The third in a row stops the run with the error.
		'''
		with self.sessionmaker() as session:
			run = self._own(session)
			run.failed_batches = (run.failed_batches or 0) + 1
			if run.failed_batches >= FAILED_BATCHES_TO_STOP:
				run.stopped_from = run.state
				run.state = RUN_STOPPED
				run.error = '%s: %s' % (STOP_FAILED_BATCHES, error)
				self._release(session, run)
				logger.error('Reconciliation run %s stopped after %d failed batches: %s' % (run.id, FAILED_BATCHES_TO_STOP, error))
			else:
				session.execute(RENEW_SQL, {'s': self.ownership_seconds, 'id': run.id, 'g': run.generation})
			session.commit()

	def eligible(self, identity):
		'''	This process's provider may work on a run bound to `identity`: it exists, its self-check
			holds (S-12), and it has that identity
		'''
		storage = self.runtime.storage
		return storage.provider is not None and bool(storage.active) and storage.identity == identity

	def give_up(self, why):
		'''	Release the run without writing anything about the batch in hand, so that an eligible worker
			can take it over; a run that no eligible worker serves is stopped by `stop_unserved()`
		'''
		with self.sessionmaker() as session:
			run = self._own(session)
			logger.warning('Reconciliation run %s released: %s' % (run.id, why))
			self._release(session, run)
			session.commit()

	def work(self):
		with self.sessionmaker() as session:
			run = self._own(session, lock=False)
			state, cursor, identity = run.state, run.cursor, run.storage_identity
			session.commit()
		if state in (RUN_RUNNING, RUN_REMOVING) and not self.eligible(identity):
			return self.give_up('the storage provider of this process is not active for the run\'s store')
		if state == RUN_RUNNING:
			return self.list_batch(cursor, identity)
		if state == RUN_REMOVING:
			return self.remove_batch(identity)
		with self.sessionmaker() as session:
			run = self._own(session)
			self._release(session, run)
			session.commit()

	# Listing (AR-3, AR-4)

	def list_batch(self, cursor, identity):
		try:
			page = self.provider.list_page(cursor, limit=LIST_PAGE_SIZE)
		except Exception as err:
			return self._batch_failed('listing: %s' % (getattr(err, 'reason', None) or type(err).__name__))
		retention = self.provider.retention() if page.cursor is None else None
		if not self.eligible(identity):
			# A page read while the provider stopped being eligible is not written
			return self.give_up('the storage provider stopped being active during listing')

		with self.sessionmaker() as session:
			run = self._own(session)
			now = session.execute(text('SELECT now()')).scalar()
			threshold = now - datetime.timedelta(seconds=run.minimum_age_seconds)
			parsed = [(item, self.provider.parse(item.name)) for item in page.items]
			uuids = sorted({p.uuid for _, p in parsed if not p.foreign})
			held = {r[0] for r in session.execute(HELD_SQL, {'uuids': uuids})} if uuids else set()

			rows = []
			counts = {LIST_CANDIDATES: 0, LIST_PROTECTED: 0, LIST_FOREIGN: 0}
			referenced = 0
			for item, p in parsed:
				if p.foreign:
					kind = LIST_FOREIGN
				elif p.uuid in held:
					referenced += 1
					continue
				elif item.modified is not None and item.modified <= threshold:
					kind = LIST_CANDIDATES
				else:
					kind = LIST_PROTECTED
				counts[kind] += 1
				rows.append({'run_id': run.id, 'name': item.name, 'attachment_uuid': p.uuid, 'size': item.size,
					'last_modified': item.modified, 'list': kind})
			if rows:
				session.execute(insert(ReconcileObject.__table__), rows)

			run.referenced += referenced
			run.candidates += counts[LIST_CANDIDATES]
			run.protected += counts[LIST_PROTECTED]
			run.foreign += counts[LIST_FOREIGN]
			run.failed_batches = 0
			if page.cursor is None:
				run.state = RUN_COMPLETE
				run.cursor = None
				run.retention = retention
				run.completed_at = now
				self._release(session, run)
				logger.warning('Reconciliation run %s complete: %d referenced, %d candidates, %d protected, %d foreign'
					% (run.id, run.referenced, run.candidates, run.protected, run.foreign))
			else:
				run.cursor = page.cursor
				session.execute(RENEW_SQL, {'s': self.ownership_seconds, 'id': run.id, 'g': run.generation})
			session.commit()

	# Removal (FR-5a, AR-3)

	def remove_batch(self, identity):
		with self.sessionmaker() as session:
			run = self._own(session, lock=False)
			age = run.removal_minimum_age_seconds
			batch = [tuple(r) for r in session.execute(NEXT_CANDIDATES_SQL, {'id': run.id, 'n': REMOVE_BATCH_SIZE})]
			session.commit()
		if not batch:
			return self.finish()

		names = [name for name, _ in batch]
		try:
			states = {s.name: s for s in self.provider.stat(names)}
		except Exception as err:
			return self._batch_failed('state: %s' % (getattr(err, 'reason', None) or type(err).__name__))

		# The index and the age, checked just before the removal request. The generation is confirmed
		# first: a worker whose loss of the run is visible at this check sends nothing. One that loses
		# the run after it can still send the request it prepared (S-7)
		with self.sessionmaker() as session:
			self._own(session, lock=False)
			now = session.execute(text('SELECT now()')).scalar()
			uuids = sorted({u for _, u in batch if u})
			held = {r[0] for r in session.execute(HELD_SQL, {'uuids': uuids})} if uuids else set()
			session.commit()
		threshold = now - datetime.timedelta(seconds=age)

		outcomes, to_remove = {}, []
		for name, attachment in batch:
			s = states.get(name)
			if s is None or s.state not in (STATE_PRESENT, STATE_ABSENT):
				continue                                   # unknown: no outcome in this batch
			if s.state == STATE_ABSENT:
				outcomes[name] = (OUTCOME_ABSENT, None)
			elif attachment in held:
				outcomes[name] = (OUTCOME_SKIPPED, SKIP_IN_INDEX)
			elif s.modified is None:
				outcomes[name] = (OUTCOME_SKIPPED, SKIP_NO_TIME)
			elif s.modified > threshold:
				outcomes[name] = (OUTCOME_SKIPPED, SKIP_TOO_YOUNG)
			else:
				to_remove.append(name)

		if not self.eligible(identity):
			# The provider stopped being eligible while the state checks were answering: no removal
			# is sent through it, and none of this batch's checks is written
			return self.give_up('the storage provider stopped being active before the removal request')

		if to_remove:
			for r in self.provider.remove(to_remove):
				outcomes[r.name] = (OUTCOME_REMOVED, None) if r.removed else (OUTCOME_FAILED, r.error or 'error')

		if not outcomes:
			reasons = sorted({(states.get(n).reason if states.get(n) else 'no-answer') or 'unknown' for n in names})
			return self._batch_failed('state of every object in the batch is unknown (%s)' % ', '.join(reasons))

		with self.sessionmaker() as session:
			run = self._own(session)
			for name, (outcome, error) in outcomes.items():
				session.execute(OUTCOME_SQL, {'id': run.id, 'name': name, 'outcome': outcome, 'error': error})
			run.failed_batches = 0
			session.execute(RENEW_SQL, {'s': self.ownership_seconds, 'id': run.id, 'g': run.generation})
			session.commit()

	def finish(self):
		with self.sessionmaker() as session:
			run = self._own(session)
			pending = session.execute(NEXT_CANDIDATES_SQL, {'id': run.id, 'n': 1}).first()
			if pending is not None:
				session.commit()
				return
			run.state = RUN_FINISHED
			run.finished_at = session.execute(text('SELECT now()')).scalar()
			self._release(session, run)
			counts = {k: v for k, v in session.execute(OUTCOMES_SQL, {'id': run.id})}
			session.commit()
		logger.warning('Reconciliation run finished: %s' % ', '.join('%s=%s' % (k, v) for k, v in sorted(counts.items(), key=str)))
