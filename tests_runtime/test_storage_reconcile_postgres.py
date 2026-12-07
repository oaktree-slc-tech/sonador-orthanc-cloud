'''	Storage reconciliation against PostgreSQL (oak-tree/medical-imaging/orthanc-sonador#68; the tests of
	contract S-7 of oak-tree/medical-imaging/imaging-development-env#108).

	The Orthanc index is reduced to `resources` and `attachedfiles`. The store is a double that
	lists in name order and can be paused or changed between the calls of a batch; the workers are
	the real `ReconcileWorker`. Everything runs in a schema of its own in the scratch database:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, json, threading, datetime, uuid, types

import pytest

pytest.importorskip('sqlalchemy')

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from sonador_orthanc.db.base import DbBase
from sonador_orthanc.db import deferred as deferred_models, reconcile as reconcile_models   # noqa: F401 (tables)
from sonador_orthanc.db.reconcile import ReconcileRun
from sonador_orthanc.deferred.jobs import Refusal
from sonador_orthanc.deferred import runtime as deferred_runtime
from sonador_orthanc.storage import reconcile, naming
from sonador_orthanc.storage.base import ObjectState, RemoveResult, ListItem, ListPage
from sonador_orthanc.storage.reconcile import ReconcileWorker, LostRun
from sonador_orthanc.storage.web import ReconcileStartView, ReconcileRunView, ReconcileActionView


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

SCHEMA = 'sonador_test_reconcile'
IDENTITY = 'a' * 64
OTHER_IDENTITY = 'b' * 64
DAY = 86400

INDEX_DDL = (
	'CREATE TABLE resources (internalid BIGSERIAL PRIMARY KEY, resourcetype INTEGER NOT NULL, publicid VARCHAR(64) NOT NULL UNIQUE, '
		'parentid BIGINT REFERENCES resources(internalid) ON DELETE CASCADE)',
	'CREATE TABLE attachedfiles (id BIGINT NOT NULL REFERENCES resources(internalid) ON DELETE CASCADE, filetype INTEGER NOT NULL, '
		'uuid VARCHAR(64) NOT NULL, PRIMARY KEY (id, filetype))',
)


@pytest.fixture(scope='module')
def engine():
	root = create_engine(DATABASE_URL)
	with root.begin() as conn:
		conn.execute(text('DROP SCHEMA IF EXISTS %s CASCADE' % SCHEMA))
		conn.execute(text('CREATE SCHEMA %s' % SCHEMA))
	root.dispose()
	e = create_engine(DATABASE_URL, connect_args={'options': '-c search_path=%s' % SCHEMA}, pool_size=20)
	with e.begin() as conn:
		for statement in INDEX_DDL:
			conn.execute(text(statement))
	tables = [t for t in DbBase.metadata.sorted_tables if t.name.startswith('sonador_')]
	DbBase.metadata.create_all(e, tables=tables)
	yield e
	e.dispose()
	root = create_engine(DATABASE_URL)
	with root.begin() as conn:
		conn.execute(text('DROP SCHEMA IF EXISTS %s CASCADE' % SCHEMA))
	root.dispose()


@pytest.fixture
def Session(engine):
	with engine.begin() as conn:
		names = [t.name for t in DbBase.metadata.sorted_tables if t.name.startswith('sonador_')]
		conn.execute(text('TRUNCATE %s, resources, attachedfiles CASCADE' % ', '.join(names)))
		for digest in (IDENTITY, OTHER_IDENTITY):
			conn.execute(text("INSERT INTO sonador_storage_identity (digest, fields) VALUES (:d, CAST(:f AS jsonb))"),
				{'d': digest, 'f': json.dumps({'Backend': 's3', 'StoragePlugin': 'S3', 'Bucket': 'bucket-' + digest[0],
					'Naming': {'Rule': 'uuid'}})})
	return sessionmaker(bind=engine)


def now():
	return datetime.datetime.now(datetime.timezone.utc)


def old():
	return now() - datetime.timedelta(seconds=2 * DAY)


def new_uuid():
	return str(uuid.uuid4())


# Doubles

class Store:
	'''	An object store that lists in byte order. `hooks` run inside the provider call, before it
		answers, to pause it or change the database meanwhile.
	'''
	def __init__(self, naming_rule=None):
		self.naming = naming_rule or naming.BareUuidNaming()
		self.objects = {}
		self.hooks = {}
		self.fail = set()               # 'list', 'stat' (unknown), 'remove'
		self.retention_state = {'Kind': 'none', 'Seconds': None}
		self.removed = []
		self.requests = []

	def put(self, name, modified=None, size=10):
		self.objects[name] = (size, modified or old())

	def _hook(self, kind):
		fn = self.hooks.pop(kind, None)
		if fn is not None:
			fn()

	def parse(self, name):
		return self.naming.parse(name)

	def list_page(self, cursor=None, limit=1000):
		self.requests.append('list')
		self._hook('list')
		if 'list' in self.fail:
			raise RuntimeError('listing failed')
		names = sorted((n for n in self.objects if cursor is None or n.encode() > cursor.encode()), key=lambda n: n.encode())
		page = names[:limit]
		items = [ListItem(n, self.objects[n][0], self.objects[n][1]) for n in page]
		return ListPage(items, page[-1] if len(names) > limit else None)

	def stat(self, names):
		self.requests.append('stat')
		self._hook('stat')
		out = []
		for n in names:
			if 'stat' in self.fail:
				out.append(ObjectState(n, 'unknown', reason='timeout'))
			elif n in self.objects:
				size, modified = self.objects[n]
				out.append(ObjectState(n, 'present', size=size, modified=modified))
			else:
				out.append(ObjectState(n, 'absent'))
		return out

	def remove(self, names):
		self._hook('remove')
		out = []
		for n in names:
			if 'remove' in self.fail:
				out.append(RemoveResult(n, False, 'AccessDenied'))
			else:
				self.objects.pop(n, None)
				self.removed.append(n)
				out.append(RemoveResult(n, True))
		return out

	def retention(self):
		return dict(self.retention_state)


class Storage:
	def __init__(self, store, identity=IDENTITY, active=True, minimum_age=DAY):
		self.provider, self.identity, self.active = store, identity, active
		self.settings = {'ReconcileMinimumAgeSeconds': minimum_age}
		self.reason = None if active else 'self-check-failed'
		self.retention = {'Kind': 'unknown', 'Seconds': None, 'Reason': 'not-read'}


class Runtime:
	def __init__(self, Session, store=None, identity=IDENTITY, minimum_age=DAY, epoch=None):
		self.sessionmaker = Session
		self.storage = Storage(store or Store(), identity=identity, minimum_age=minimum_age)
		self.registry = types.SimpleNamespace(epoch=epoch or new_uuid())
		self.settings = types.SimpleNamespace(OwnershipSeconds=60)


def process(Session, epoch, identity=IDENTITY, active=True, reconcile_capable=True, hostname=None):
	with Session() as s:
		s.execute(text('''INSERT INTO sonador_deferred_process (epoch, hostname, version, provider_active, storage_identity,
				intervals, capabilities, enable, worker, refusal_active)
			VALUES (:e, :h, '1', :a, :i, '{}', CAST(:c AS jsonb), false, false, false)
			ON CONFLICT (epoch) DO UPDATE SET provider_active = :a, storage_identity = :i, heartbeat_at = now(), capabilities = CAST(:c AS jsonb)'''),
			{'e': epoch, 'h': hostname or epoch[:8], 'a': active, 'i': identity, 'c': json.dumps({'reconcile': reconcile_capable})})
		s.commit()


def index(Session, *uuids):
	with Session() as s:
		for u in uuids:
			rid = s.execute(text("INSERT INTO resources (resourcetype, publicid) VALUES (3, :p) RETURNING internalid"), {'p': new_uuid()}).scalar()
			s.execute(text('INSERT INTO attachedfiles (id, filetype, uuid) VALUES (:id, 1, :u)'), {'id': rid, 'u': u})
		s.commit()


def worker(runtime):
	process(runtime.sessionmaker, runtime.registry.epoch, runtime.storage.identity)
	return ReconcileWorker(runtime)


def drive(w, until, limit=200):
	for _ in range(limit):
		w.run_once()
		if until():
			return
	raise AssertionError('the run did not reach the expected state')


def run_row(Session, run_id):
	with Session() as s:
		return s.get(ReconcileRun, run_id)


def state(Session, run_id):
	return run_row(Session, run_id).state


def start(Session, runtime, body=None):
	with Session() as s:
		run = reconcile.start(s, runtime, body, requester={'Username': 'admin'})
		s.commit()
		return run.id


def remove(Session, runtime, run_id, body=None):
	with Session() as s:
		run = reconcile.request_removal(s, runtime, run_id, {'SingleDatabase': True} if body is None else body,
			requester={'Username': 'admin'})
		recorded = types.SimpleNamespace(removal_requested_at=run.removal_requested_at,
			removal_minimum_age_seconds=run.removal_minimum_age_seconds)
		s.commit()
		return recorded


def items(Session, run_id, list_name, limit=1000):
	out, since = [], None
	with Session() as s:
		run = s.get(ReconcileRun, run_id)
		while True:
			page = reconcile.list_json(s, run, list_name, since, limit)
			out.extend(page['Items'])
			if page['End'] or page['Next'] is None or not page['Items']:
				return out, page
			since = page['Next']


def report(Session, run_id):
	with Session() as s:
		return reconcile.run_json(s, s.get(ReconcileRun, run_id))


@pytest.fixture
def setup(Session):
	'''	A store with two referenced objects, three old orphans, one young orphan and one foreign object
	'''
	store = Store()
	referenced = sorted(new_uuid() for _ in range(2))
	orphans = sorted(new_uuid() for _ in range(3))
	young = new_uuid()
	for u in referenced + orphans:
		store.put(u)
	store.put(young, modified=now())
	store.put('readme.txt')
	index(Session, *referenced)
	rt = Runtime(Session, store)
	return types.SimpleNamespace(store=store, referenced=referenced, orphans=orphans, young=young, runtime=rt, worker=worker(rt))


def complete(Session, s, page=None):
	if page:
		import sonador_orthanc.storage.reconcile as r
		r_page = r.LIST_PAGE_SIZE
		r.LIST_PAGE_SIZE = page
	try:
		run_id = start(Session, s.runtime)
		drive(s.worker, lambda: state(Session, run_id) == 'complete')
	finally:
		if page:
			r.LIST_PAGE_SIZE = r_page
	return run_id


# The report

@pytest.mark.parametrize('page', [None, 2])
def test_the_report_lists_exactly_the_orphans(Session, setup, page):
	run_id = complete(Session, setup, page)
	r = report(Session, run_id)
	assert r['Counts'] == {'Referenced': 2, 'Candidates': 3, 'Protected': 1, 'Foreign': 1}
	assert [i['Name'] for i in items(Session, run_id, 'candidates')[0]] == setup.orphans
	assert [i['Attachment'] for i in items(Session, run_id, 'protected')[0]] == [setup.young]
	assert [(i['Name'], i['Attachment']) for i in items(Session, run_id, 'foreign')[0]] == [('readme.txt', None)]
	assert r['Removal'] is None and r['Storage']['Identity'] == IDENTITY
	assert any('cannot be told apart' in l for l in r['Limits'])
	assert setup.store.removed == []                                        # a report removes nothing


def test_paging_reads_to_the_end_and_the_list_does_not_change(Session, setup):
	run_id = complete(Session, setup)
	first, last = items(Session, run_id, 'candidates', limit=1)
	assert [i['Name'] for i in first] == setup.orphans and last['End'] is True and last['Next'] is None
	setup.store.put(new_uuid())
	assert items(Session, run_id, 'candidates', limit=2)[0] == first


def test_a_list_read_while_listing_is_not_ended(Session, setup):
	import sonador_orthanc.storage.reconcile as r
	saved, r.LIST_PAGE_SIZE = r.LIST_PAGE_SIZE, 2
	try:
		run_id = start(Session, setup.runtime)
		setup.worker.run_once()
		page = items(Session, run_id, 'candidates')[1]
		assert state(Session, run_id) == 'running' and page['End'] is False
	finally:
		r.LIST_PAGE_SIZE = saved


def test_an_object_recorded_elsewhere_is_still_a_candidate(Session, setup):
	# Whether a deletion job has recorded the object, or a storage plugin queued it, does not matter (OD-17)
	with Session() as s:
		s.execute(text('''INSERT INTO sonador_deletion_job (id, level, resource, patient_id, state, priority, storage_identity,
			generation, step_size, overruns, retry_count, pause_requested, conflict_revision)
			VALUES ('00000000-0000-4000-8000-000000000001', 3, 'x', 'p', 'removed', 0, :i, 1, 1, 0, 0, false, 0)'''), {'i': IDENTITY})
		s.execute(text('''INSERT INTO sonador_deletion_object (job_id, owner_internalid, owner_publicid, owner_level, attachment_uuid,
			attachment_type, index_state, object_state, attempts) VALUES ('00000000-0000-4000-8000-000000000001', 1, 'x', 3, :u, 1,
			'index-removed', 'pending', 0)'''), {'u': setup.orphans[0]})
		s.commit()
	run_id = complete(Session, setup)
	assert setup.orphans[0] in [i['Name'] for i in items(Session, run_id, 'candidates')[0]]


# Starting a run

def test_a_second_run_is_refused_while_one_is_unfinished(Session, setup):
	run_id = start(Session, setup.runtime)
	with pytest.raises(Refusal) as err:
		start(Session, setup.runtime)
	assert (err.value.status, err.value.reason, err.value.extra['ID']) == (409, 'run-unfinished', run_id)


def test_two_starts_at_the_same_instant_leave_one_run(Session, setup):
	barrier = threading.Barrier(4)
	results = []

	def go():
		barrier.wait()
		try:
			results.append(start(Session, setup.runtime))
		except Refusal as err:
			results.append(err.reason)

	threads = [threading.Thread(target=go) for _ in range(4)]
	[t.start() for t in threads]
	[t.join() for t in threads]
	with Session() as s:
		assert s.execute(text('SELECT count(*) FROM sonador_storage_reconcile')).scalar() == 1
	assert sorted(r for r in results if r == 'run-unfinished') == ['run-unfinished'] * 3


def test_start_refusals(Session, setup):
	with pytest.raises(Refusal) as err:
		start(Session, setup.runtime, {'MinimumAgeSeconds': 60})
	assert (err.value.status, err.value.reason) == (400, 'age-too-low')
	setup.runtime.storage.active = False
	with pytest.raises(Refusal) as err:
		start(Session, setup.runtime)
	assert (err.value.status, err.value.reason) == (503, 'storage-inactive')
	setup.runtime.storage.active = True
	process(Session, new_uuid(), identity=OTHER_IDENTITY)
	with pytest.raises(Refusal) as err:
		start(Session, setup.runtime)
	assert (err.value.status, err.value.reason) == (409, 'storage-mismatch')


# The removal request

def test_removal_needs_the_statement_and_takes_no_names(Session, setup):
	run_id = complete(Session, setup)
	for body, reason in (({}, 'statement-required'), ({'SingleDatabase': False}, 'statement-required'),
			({'SingleDatabase': True, 'Names': [setup.referenced[0]]}, 'invalid-body'),
			({'SingleDatabase': True, 'Keys': ['x']}, 'invalid-body'),
			({'SingleDatabase': True, 'MinimumAgeSeconds': 60}, 'age-too-low')):
		with pytest.raises(Refusal) as err:
			remove(Session, setup.runtime, run_id, body)
		assert (err.value.status, err.value.reason) == (400, reason), body
	assert state(Session, run_id) == 'complete'


def test_removal_of_a_run_still_listing_is_refused(Session, setup):
	run_id = start(Session, setup.runtime)
	with pytest.raises(Refusal) as err:
		remove(Session, setup.runtime, run_id)
	assert (err.value.status, err.value.reason) == (409, 'not-complete')


def test_the_first_removal_request_decides(Session, setup):
	run_id = complete(Session, setup)
	first = remove(Session, setup.runtime, run_id, {'SingleDatabase': True, 'MinimumAgeSeconds': 2 * DAY - 3600})
	again = remove(Session, setup.runtime, run_id, {'SingleDatabase': True, 'MinimumAgeSeconds': 2 * DAY - 3600})
	assert again.removal_requested_at == first.removal_requested_at
	for asked in (None, 3 * DAY):
		with pytest.raises(Refusal) as err:
			remove(Session, setup.runtime, run_id, {'SingleDatabase': True, 'MinimumAgeSeconds': asked} if asked else None)
		assert (err.value.status, err.value.reason) == (409, 'removal-requested')
		assert err.value.extra['Removal']['MinimumAgeSeconds'] == 2 * DAY - 3600


def test_two_removal_requests_at_once_with_different_ages(Session, setup):
	run_id = complete(Session, setup)
	barrier = threading.Barrier(2)
	results = {}

	def go(age):
		barrier.wait()
		try:
			remove(Session, setup.runtime, run_id, {'SingleDatabase': True, 'MinimumAgeSeconds': age})
			results[age] = 'accepted'
		except Refusal as err:
			results[age] = (err.reason, err.extra['Removal']['MinimumAgeSeconds'])

	threads = [threading.Thread(target=go, args=(age,)) for age in (DAY, DAY + 60)]
	[t.start() for t in threads]
	[t.join() for t in threads]
	accepted = [a for a, r in results.items() if r == 'accepted']
	assert len(accepted) == 1
	refused = [r for r in results.values() if r != 'accepted']
	assert refused == [('removal-requested', accepted[0])]
	assert run_row(Session, run_id).removal_minimum_age_seconds == accepted[0]


# Removal

def remove_all(Session, s, run_id, body=None):
	remove(Session, s.runtime, run_id, body)
	drive(s.worker, lambda: state(Session, run_id) in ('finished', 'stopped'))
	return report(Session, run_id)


def outcomes(Session, run_id):
	return {i['Name']: (i['Outcome'], i.get('Error')) for i in items(Session, run_id, 'candidates')[0]}


def test_removal_removes_the_candidates_and_nothing_else(Session, setup):
	run_id = complete(Session, setup)
	r = remove_all(Session, setup, run_id)
	assert r['State'] == 'finished'
	assert r['Removal']['Outcomes'] == {'Removed': 3, 'Absent': 0, 'Skipped': 0, 'Failed': 0, 'Pending': 0}
	assert sorted(setup.store.removed) == setup.orphans
	assert set(setup.store.objects) == set(setup.referenced) | {setup.young, 'readme.txt'}


def test_objects_changed_since_the_report_are_checked_again(Session, setup):
	run_id = complete(Session, setup)
	gone, uploaded, rewritten = setup.orphans
	del setup.store.objects[gone]                     # removed by someone else meanwhile
	index(Session, uploaded)                          # uploaded again, and now held by the index
	setup.store.put(rewritten, modified=now())        # written again under its name: a new object
	r = remove_all(Session, setup, run_id)
	assert outcomes(Session, run_id) == {gone: ('absent', None), uploaded: ('skipped', None), rewritten: ('skipped', None)}
	assert r['State'] == 'finished' and r['Removal']['Outcomes']['Skipped'] == 2
	assert setup.store.removed == []


def test_the_caller_can_narrow_by_age(Session, setup):
	run_id = complete(Session, setup)
	setup.store.put(setup.orphans[0], modified=now() - datetime.timedelta(seconds=DAY + 600))
	remove_all(Session, setup, run_id, {'SingleDatabase': True, 'MinimumAgeSeconds': DAY + 3600})
	assert outcomes(Session, run_id)[setup.orphans[0]] == ('skipped', None)
	assert sorted(setup.store.removed) == setup.orphans[1:]


def test_a_failed_removal_is_counted_and_not_success(Session, setup):
	run_id = complete(Session, setup)
	setup.store.fail.add('remove')
	r = remove_all(Session, setup, run_id)
	assert r['State'] == 'finished' and r['Removal']['Outcomes']['Failed'] == 3
	assert set(o for o, _ in outcomes(Session, run_id).values()) == {'failed'}
	assert all(e == 'AccessDenied' for _, e in outcomes(Session, run_id).values())


def test_retention_is_reported_and_removal_proceeds(Session, setup):
	setup.store.retention_state = {'Kind': 'versioning', 'Seconds': None, 'Status': 'Enabled'}
	run_id = complete(Session, setup)
	r = remove_all(Session, setup, run_id)
	assert r['Storage']['Retention']['Kind'] == 'versioning'
	assert r['State'] == 'finished' and r['Removal']['Outcomes']['Removed'] == 3


# Failure, interruption and ownership

def test_three_failed_batches_stop_the_run_and_it_resumes(Session, setup):
	run_id = start(Session, setup.runtime)
	setup.store.fail.add('list')
	for _ in range(3):
		setup.worker.run_once()
	row = run_row(Session, run_id)
	assert (row.state, row.stopped_from) == ('stopped', 'running') and row.error.startswith('failed-batches')
	assert report(Session, run_id)['State'] == 'stopped'
	# A stopped run does not hold up a new run, and it is not resumed while another is unfinished
	other = start(Session, setup.runtime)
	with Session() as s:
		with pytest.raises(Refusal) as err:
			reconcile.resume(s, setup.runtime, run_id)
	assert err.value.reason == 'run-unfinished'
	with Session() as s:
		s.execute(text("UPDATE sonador_storage_reconcile SET state = 'finished' WHERE id = :id"), {'id': other})
		s.commit()
	setup.store.fail.clear()
	with Session() as s:
		reconcile.resume(s, setup.runtime, run_id)
		s.commit()
	drive(setup.worker, lambda: state(Session, run_id) == 'complete')


def test_removal_stops_when_the_store_cannot_be_asked(Session, setup):
	run_id = complete(Session, setup)
	setup.store.fail.add('stat')
	r = remove_all(Session, setup, run_id)
	assert (r['State'], r['StoppedFrom']) == ('stopped', 'removing') and r['Removal']['Outcomes']['Pending'] == 3
	assert setup.store.removed == []


def expire(Session, run_id):
	with Session() as s:
		s.execute(text("UPDATE sonador_storage_reconcile SET ownership_expires_at = now() - interval '1 second' WHERE id = :id"), {'id': run_id})
		s.commit()


@pytest.mark.parametrize('phase', ['listing', 'removal'])
def test_a_run_whose_process_is_killed_is_continued_and_the_old_holder_writes_nothing(Session, setup, phase):
	import sonador_orthanc.storage.reconcile as r
	saved = (r.LIST_PAGE_SIZE, r.REMOVE_BATCH_SIZE)
	r.LIST_PAGE_SIZE, r.REMOVE_BATCH_SIZE = 2, 1
	try:
		if phase == 'listing':
			run_id = start(Session, setup.runtime)
		else:
			run_id = complete(Session, setup)
			remove(Session, setup.runtime, run_id)
		setup.worker.run_once()                                  # one batch, then the process is gone
		expire(Session, run_id)
		other = worker(Runtime(Session, setup.store))
		final = 'complete' if phase == 'listing' else 'finished'
		drive(other, lambda: state(Session, run_id) == final)
		before = report(Session, run_id)
		setup.worker.run_once()                                  # the former holder returns
		assert setup.worker.owned is None
		assert report(Session, run_id) == before
		if phase == 'listing':
			assert before['Counts'] == {'Referenced': 2, 'Candidates': 3, 'Protected': 1, 'Foreign': 1}
		else:
			assert before['Removal']['Outcomes']['Removed'] == 3 and sorted(setup.store.removed) == setup.orphans
	finally:
		r.LIST_PAGE_SIZE, r.REMOVE_BATCH_SIZE = saved


def take_over(Session, run_id, epoch):
	with Session() as s:
		s.execute(text('UPDATE sonador_storage_reconcile SET generation = generation + 1, owner_epoch = :e WHERE id = :id'),
			{'e': epoch, 'id': run_id})
		s.commit()


def test_a_listing_answer_after_the_run_was_lost_writes_nothing(Session, setup):
	run_id = start(Session, setup.runtime)
	setup.store.hooks['list'] = lambda: take_over(Session, run_id, 'another-worker')
	setup.worker.run_once()
	row = run_row(Session, run_id)
	assert (row.cursor, row.candidates, row.referenced, row.state) == (None, 0, 0, 'running')
	with Session() as s:
		assert s.execute(text('SELECT count(*) FROM sonador_storage_reconcile_object')).scalar() == 0


def test_a_removal_answer_after_the_run_was_lost_writes_nothing(Session, setup):
	run_id = complete(Session, setup)
	remove(Session, setup.runtime, run_id)
	setup.worker.claim()
	setup.store.hooks['remove'] = lambda: take_over(Session, run_id, 'another-worker')
	with pytest.raises(LostRun):
		setup.worker.work()
	# The request it had prepared was sent; nothing was written
	assert sorted(setup.store.removed) == setup.orphans
	assert report(Session, run_id)['Removal']['Outcomes']['Pending'] == 3


def test_a_worker_that_lost_the_run_before_the_removal_request_sends_nothing(Session, setup):
	run_id = complete(Session, setup)
	remove(Session, setup.runtime, run_id)
	setup.worker.claim()
	setup.store.hooks['stat'] = lambda: take_over(Session, run_id, 'another-worker')
	with pytest.raises(LostRun):
		setup.worker.work()
	assert setup.store.removed == []


# The local provider of a worker that holds a run (S-12 self-check)

def deactivate(setup):
	setup.runtime.storage.active = False
	setup.runtime.storage.reason = 'self-check-failed'


def assert_released_untouched(Session, run_id, state_):
	row = run_row(Session, run_id)
	assert (row.state, row.owner_epoch, row.ownership_expires_at) == (state_, None, None)


def test_a_provider_no_longer_active_between_batches_sends_nothing_and_releases_the_run(Session, setup):
	run_id = complete(Session, setup)
	remove(Session, setup.runtime, run_id)
	assert setup.worker.claim() == run_id
	deactivate(setup)
	setup.store.requests.clear()
	setup.worker.run_once()
	assert setup.worker.owned is None and setup.store.removed == []
	assert setup.store.requests == []                                         # no request through the provider at all
	assert report(Session, run_id)['Removal']['Outcomes']['Pending'] == 3
	assert_released_untouched(Session, run_id, 'removing')
	# An eligible worker of the same store takes it over with no request
	other = worker(Runtime(Session, setup.store))
	drive(other, lambda: state(Session, run_id) == 'finished')
	assert sorted(setup.store.removed) == setup.orphans


def test_a_provider_that_stops_being_active_during_the_state_checks_sends_no_removal(Session, setup):
	run_id = complete(Session, setup)
	remove(Session, setup.runtime, run_id)
	setup.store.hooks['stat'] = lambda: deactivate(setup)
	setup.worker.run_once()
	assert setup.store.removed == []
	assert report(Session, run_id)['Removal']['Outcomes']['Pending'] == 3      # no outcome from the checks either
	assert_released_untouched(Session, run_id, 'removing')
	setup.worker.run_once()                                                   # an inactive provider does not claim again
	assert setup.worker.owned is None and setup.store.removed == []


def test_a_provider_that_stops_being_active_during_listing_writes_nothing(Session, setup):
	run_id = start(Session, setup.runtime)
	setup.store.hooks['list'] = lambda: deactivate(setup)
	setup.worker.run_once()
	row = run_row(Session, run_id)
	assert (row.cursor, row.candidates, row.referenced, row.foreign) == (None, 0, 0, 0)
	assert_released_untouched(Session, run_id, 'running')
	with Session() as s:
		assert s.execute(text('SELECT count(*) FROM sonador_storage_reconcile_object')).scalar() == 0


# The store a run is bound to (FR-12)

def test_a_run_is_stopped_when_no_live_worker_has_its_store_and_resumes_when_they_agree(Session, setup):
	run_id = complete(Session, setup)
	remove(Session, setup.runtime, run_id)
	# The bucket or root path changes on the only worker: its provider now has another identity
	moved = Runtime(Session, setup.store, identity=OTHER_IDENTITY, epoch=setup.runtime.registry.epoch)
	process(Session, moved.registry.epoch, OTHER_IDENTITY)
	w = ReconcileWorker(moved)
	w.run_once()
	row = run_row(Session, run_id)
	assert (row.state, row.stopped_from) == ('stopped', 'removing') and row.error.startswith('storage-identity')
	assert setup.store.removed == []
	with Session() as s:
		with pytest.raises(Refusal) as err:
			reconcile.resume(s, moved, run_id)
	assert (err.value.status, err.value.reason) == (409, 'storage-mismatch')
	# The earlier configuration returns: the instances agree on the run's identity again
	process(Session, setup.runtime.registry.epoch, IDENTITY)
	with Session() as s:
		reconcile.resume(s, setup.runtime, run_id)
		s.commit()
	drive(setup.worker, lambda: state(Session, run_id) == 'finished')
	assert sorted(setup.store.removed) == setup.orphans


def test_a_worker_for_another_store_does_not_claim_the_run(Session, setup):
	run_id = start(Session, setup.runtime)
	foreign_worker = worker(Runtime(Session, Store(), identity=OTHER_IDENTITY))
	assert foreign_worker.claim() is None
	assert run_row(Session, run_id).owner_epoch is None


def test_removal_is_refused_while_the_instances_disagree(Session, setup):
	run_id = complete(Session, setup)
	process(Session, new_uuid(), identity=OTHER_IDENTITY)
	with pytest.raises(Refusal) as err:
		remove(Session, setup.runtime, run_id)
	assert (err.value.status, err.value.reason) == (409, 'storage-mismatch')
	assert run_row(Session, run_id).removal_requested_at is None


# Routes and access (S-11)

class Output:
	def __init__(self):
		self.status, self.body = None, None

	def SetHttpHeader(self, key, value):
		pass

	def SendHttpStatus(self, status, body):
		self.status, self.body = status, body

	def AnswerBuffer(self, body, mtype):
		self.status, self.body = 200, body


class Manager:
	def get_internal_imageserver(self):
		return types.SimpleNamespace(admin_verify_user_credentials=lambda *a: (_ for _ in ()).throw(ConnectionError('refused')))


ADMIN = types.SimpleNamespace(is_superuser=True, _objectdata={'username': 'admin', 'pk': 1})
STAFF = types.SimpleNamespace(is_superuser=False, _objectdata={'username': 'staff', 'pk': 2})


def call(view, Session, method, uri, user=None, body=None, get=None):
	output = Output()
	request = {'method': method, 'headers': {}, 'get': get or {}}
	if user is not None:
		request['user'] = user
	if body is not None:
		request['body'] = json.dumps(body).encode()
	view.as_view(sonador_manager=Manager(), sessionmaker=Session)(output, uri, **request)
	return output.status or 200, json.loads(output.body) if output.body else None


@pytest.fixture
def current(setup):
	saved, deferred_runtime.CURRENT = deferred_runtime.CURRENT, setup.runtime
	yield setup
	deferred_runtime.CURRENT = saved


def test_the_routes(Session, current):
	status, body = call(ReconcileStartView, Session, 'POST', '/sonador/storage/reconcile', ADMIN, {})
	assert status == 202 and body['Path'] == '/sonador/storage/reconcile/' + body['ID']
	run_id = body['ID']
	drive(current.worker, lambda: state(Session, run_id) == 'complete')
	status, run = call(ReconcileRunView, Session, 'GET', body['Path'], ADMIN)
	assert status == 200 and run['State'] == 'complete' and run['Requester']['Username'] == 'admin'
	status, page = call(ReconcileRunView, Session, 'GET', body['Path'], ADMIN, get={'list': 'candidates', 'limit': '2'})
	assert status == 200 and len(page['Items']) == 2 and page['End'] is False and page['Next'] == current.orphans[1]
	status, page = call(ReconcileRunView, Session, 'GET', body['Path'], ADMIN, get={'list': 'candidates', 'since': page['Next']})
	assert [i['Name'] for i in page['Items']] == current.orphans[2:] and page['End'] is True and page['Next'] is None
	assert call(ReconcileRunView, Session, 'GET', body['Path'], ADMIN, get={'list': 'everything'})[0] == 400
	assert call(ReconcileActionView, Session, 'POST', body['Path'] + '/remove', ADMIN, {'SingleDatabase': True})[0] == 202
	assert call(ReconcileActionView, Session, 'POST', body['Path'] + '/remove', ADMIN, {'SingleDatabase': True})[0] == 202
	status, refused = call(ReconcileActionView, Session, 'POST', body['Path'] + '/remove', ADMIN,
		{'SingleDatabase': True, 'MinimumAgeSeconds': 2 * DAY})
	assert (status, refused['Reason'], refused['Removal']['MinimumAgeSeconds']) == (409, 'removal-requested', DAY)
	status, resumed = call(ReconcileActionView, Session, 'POST', body['Path'] + '/resume', ADMIN)
	assert status == 200 and resumed['State'] == 'removing'
	assert call(ReconcileRunView, Session, 'GET', '/sonador/storage/reconcile/' + new_uuid(), ADMIN)[0] == 404


def test_a_user_who_is_not_an_administrator_is_refused_on_every_route(Session, current):
	run_id = start(Session, current.runtime)
	path = '/sonador/storage/reconcile/' + run_id
	for user in (STAFF, None):
		assert call(ReconcileStartView, Session, 'POST', '/sonador/storage/reconcile', user, {})[0] == 403
		assert call(ReconcileRunView, Session, 'GET', path, user)[0] == 403
		assert call(ReconcileRunView, Session, 'GET', path, user, get={'list': 'candidates'})[0] == 403
		assert call(ReconcileActionView, Session, 'POST', path + '/remove', user, {'SingleDatabase': True})[0] == 403
		assert call(ReconcileActionView, Session, 'POST', path + '/resume', user)[0] == 403
	with Session() as s:
		assert s.execute(text('SELECT count(*) FROM sonador_storage_reconcile')).scalar() == 1
	assert run_row(Session, run_id).removal_requested_at is None
