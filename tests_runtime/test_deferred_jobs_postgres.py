'''	Deferred deletion against PostgreSQL: acceptance, scope, admission, overlap, cancellation,
	submissions and conflicts (oak-tree/medical-imaging/orthanc-sonador#62); the guard in the database
	and the excluded set (oak-tree/medical-imaging/orthanc-sonador#64); and the worker
	(oak-tree/medical-imaging/orthanc-sonador#63).

	The Orthanc index is reduced to the tables these use (`resources`, `attachedfiles`,
	`globalproperties`), with the guard of migration 9e4c1b7a3d58 installed on them. The native delete
	and the storage provider are doubles. Everything runs in a schema of its own in the scratch database:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, importlib.util, json, threading, time, types, uuid

import pytest

pytest.importorskip('sqlalchemy')
pytest.importorskip('alembic')

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from sonador_orthanc.db.base import DbBase
from sonador_orthanc.db import deferred as deferred_models, deletion as deletion_models, configuration as configuration_models, cache as cache_models
from sonador_orthanc.deferred import jobs, actions, guard, barrier, settings as deferred_settings
from sonador_orthanc.deferred.worker import Worker
from sonador_orthanc.storage.base import ObjectState, RemoveResult


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

SCHEMA = 'sonador_test_deferred'
IDENTITY = 'a' * 64
VERSIONS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'alembic', 'versions')

INDEX_DDL = (
	'CREATE TABLE resources (internalid BIGSERIAL PRIMARY KEY, resourcetype INTEGER NOT NULL, publicid VARCHAR(64) NOT NULL UNIQUE, '
		'parentid BIGINT REFERENCES resources(internalid) ON DELETE CASCADE, childcount INTEGER)',
	'CREATE TABLE attachedfiles (id BIGINT NOT NULL REFERENCES resources(internalid) ON DELETE CASCADE, filetype INTEGER NOT NULL, '
		'uuid VARCHAR(64) NOT NULL, compressedsize BIGINT, uncompressedsize BIGINT, compressiontype INTEGER, uncompressedhash VARCHAR(40), '
		'compressedhash VARCHAR(40), revision INTEGER, customdata BYTEA, PRIMARY KEY (id, filetype))',
	'CREATE TABLE globalproperties (property INTEGER PRIMARY KEY, value TEXT)',
	"INSERT INTO globalproperties VALUES (1, '6'), (4, '10')",
)


def load_guard_migration():
	spec = importlib.util.spec_from_file_location('deletion_guard', os.path.join(VERSIONS, '9e4c1b7a3d58_deletion_guard.py'))
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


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
	g = load_guard_migration()
	with e.begin() as conn:
		conn.execute(text('CREATE SEQUENCE sonador_deletion_guard_trip'))
		conn.execute(text(g.GUARD_FUNCTION))
		conn.execute(text('CREATE TRIGGER sonador_deletion_guard BEFORE INSERT OR UPDATE OF publicid, parentid, resourcetype '
			'ON resources FOR EACH ROW EXECUTE PROCEDURE sonador_deletion_guard()'))
		conn.execute(text('CREATE TRIGGER sonador_deletion_guard_file BEFORE INSERT OR UPDATE ON attachedfiles '
			'FOR EACH ROW EXECUTE PROCEDURE sonador_deletion_guard()'))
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
		conn.execute(text("INSERT INTO sonador_storage_identity (digest, fields) VALUES (:d, '{}')"), {'d': IDENTITY})
	return sessionmaker(bind=engine)


# Doubles

class Store:
	'''	An object store: names present, and a switch for failures
	'''
	def __init__(self):
		self.objects, self.fail_removal, self.unknown = set(), False, False

	def names(self, uuid, atype):
		return [uuid]

	def stat(self, names):
		if self.unknown:
			return [ObjectState(n, 'unknown', reason='timeout') for n in names]
		return [ObjectState(n, 'present' if n in self.objects else 'absent') for n in names]

	def remove(self, names):
		if self.fail_removal:
			return [RemoveResult(n, False, 'AccessDenied') for n in names]
		for n in names:
			self.objects.discard(n)
		return [RemoveResult(n, True) for n in names]

	def retention(self):
		return {'Kind': 'none', 'Seconds': None}


class Runtime:
	def __init__(self, Session, store=None, identity=IDENTITY, **overrides):
		conf = {'DeferredDelete': dict({'Enable': True, 'ThrottleMs': 0, 'StepBudgetMs': 2000, 'OwnershipSeconds': 60,
			'PurgeGraceSeconds': 0, 'StorageMaxAttempts': 2, 'MaxOpenJobs': 100}, **overrides)}
		self.settings = deferred_settings.DeferredSettings(conf)
		self.sessionmaker = Session
		store = store or Store()
		self.store = store
		self.storage = types.SimpleNamespace(active=True, identity=identity, provider=store, reason=None,
			retention={'Kind': 'none', 'Seconds': None})
		self.registry = types.SimpleNamespace(epoch=str(uuid.uuid4()), version='dev')
		self.barrier = None


def register_process(Session, **fields):
	row = dict(epoch=str(uuid.uuid4()), hostname='h-' + uuid.uuid4().hex[:6], version='dev', enable=True, worker=True,
		refusal_active=True, provider_active=True, storage_identity=IDENTITY, transaction_mode='ReadCommitted', intervals={},
		capabilities={})
	row.update(fields)
	with Session() as s:
		s.add(deferred_models.DeferredProcess(**row))
		s.commit()
	return row['epoch']


def enable_guard(Session, enabled=True):
	with Session() as s:
		verb = 'ENABLE' if enabled else 'DISABLE'
		s.execute(text('ALTER TABLE resources %s TRIGGER sonador_deletion_guard' % verb))
		s.execute(text('ALTER TABLE attachedfiles %s TRIGGER sonador_deletion_guard_file' % verb))
		s.commit()


def add_resource(Session, level, publicid, parent=None, files=(1,)):
	with Session() as s:
		parentid = None if parent is None else s.execute(text('SELECT internalid FROM resources WHERE publicid = :p'), {'p': parent}).scalar()
		rid = s.execute(text('INSERT INTO resources (resourcetype, publicid, parentid) VALUES (:t, :p, :par) RETURNING internalid'),
			{'t': level, 'p': publicid, 'par': parentid}).scalar()
		uuids = []
		for ft in files:
			u = str(uuid.uuid4())
			s.execute(text('INSERT INTO attachedfiles (id, filetype, uuid, revision) VALUES (:i, :t, :u, 0)'), {'i': rid, 't': ft, 'u': u})
			uuids.append(u)
		s.commit()
	return uuids


def make_study(Session, tag, series=2, per_series=3, store=None):
	'''	patient P-tag, study S-tag, series SE-tag-k, instances I-tag-k-n, each instance with a DICOM file
	'''
	add_resource(Session, 0, 'P-' + tag, files=())
	add_resource(Session, 1, 'S-' + tag, 'P-' + tag, files=(2,))
	instances = []
	for k in range(series):
		add_resource(Session, 2, 'SE-%s-%d' % (tag, k), 'S-' + tag, files=())
		for n in range(per_series):
			pid = 'I-%s-%d-%d' % (tag, k, n)
			u = add_resource(Session, 3, pid, 'SE-%s-%d' % (tag, k))
			instances.append((pid, u[0]))
			if store is not None:
				store.objects.add(u[0])
	return instances


def accept(Session, runtime, targets, **kw):
	with Session() as s:
		results, sub = jobs.accept(s, runtime, targets, guard_check=guard.verify, **kw)
		s.commit()
		return [(t, j.id, created) for t, j, created in results], sub


def job(Session, job_id):
	with Session() as s:
		return s.get(deletion_models.DeletionJob, job_id)


@pytest.fixture
def ready(Session):
	'''	A deployment where deferred deletion is active: the guard enabled and one live process
	'''
	enable_guard(Session)
	register_process(Session)
	yield
	enable_guard(Session, enabled=False)


# Acceptance and scope (S-3, S-4)

def test_scope_records_every_instance_and_attachment_at_acceptance(Session, ready):
	rt = Runtime(Session)
	instances = make_study(Session, 'a')
	[(_, job_id, created)], _ = accept(Session, rt, ['S-a'])
	assert created
	with Session() as s:
		rows = s.execute(text('SELECT owner_publicid, owner_level, attachment_type, index_state FROM sonador_deletion_object WHERE job_id = :j'),
			{'j': job_id}).fetchall()
	instance_rows = {r[0] for r in rows if r[1] == 3}
	assert instance_rows == {p for p, _ in instances}
	assert all(r[3] == 'pending' for r in rows if r[1] == 3 and r[2] == 1)
	# The study's own attachment goes with it, and so does the patient's (its only study); both carry no index state
	assert ('S-a', 1, 2, 'n/a') in rows
	j = job(Session, job_id)
	assert (j.level, j.resource, j.patient_id, j.study_id, j.series_id) == (1, 'S-a', 'P-a', 'S-a', None)
	assert j.storage_identity == IDENTITY and j.state == 'accepted'


def test_an_instance_stored_after_acceptance_is_refused_by_the_guard(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'b')
	accept(Session, rt, ['S-b'])
	with pytest.raises(Exception) as err:
		add_resource(Session, 3, 'I-b-late', 'SE-b-0')
	assert 'sonador-deletion-guard' in str(err.value)
	# Another patient is not affected
	make_study(Session, 'b2', series=1, per_series=1)


def test_unknown_and_instance_identifiers_answer_404_and_nothing_is_written(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'c')
	with pytest.raises(jobs.Refusal) as err:
		accept(Session, rt, ['S-c', 'nope', 'I-c-0-0'])
	assert err.value.status == 404 and err.value.reason == 'unknown-resources'
	assert set(err.value.extra['Resources']) == {'nope', 'I-c-0-0'}
	with Session() as s:
		assert s.query(deletion_models.DeletionJob).count() == 0


# Arbitration (S-5)

def test_repeated_request_and_request_under_an_ancestor_return_the_open_job(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'd')
	[(_, first, _)], _ = accept(Session, rt, ['S-d'])
	[(_, again, created)], _ = accept(Session, rt, ['S-d'])
	assert again == first and not created
	[(_, under, created)], _ = accept(Session, rt, ['SE-d-1'])
	assert under == first and not created


def test_an_ancestor_supersedes_accepted_descendants_and_waits_for_others(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'e', series=3)
	[(_, s0, _)], _ = accept(Session, rt, ['SE-e-0'])
	[(_, s1, _)], _ = accept(Session, rt, ['SE-e-1'])
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_job SET state = 'removing' WHERE id = :j"), {'j': s1})
		s.commit()
	[(_, study_job, created)], _ = accept(Session, rt, ['S-e'])
	assert created
	assert job(Session, s0).state == 'superseded' and job(Session, s0).superseded_by == study_job
	assert job(Session, s1).state == 'removing'
	# The ancestor's scope leaves out what the unfinished descendant holds
	with Session() as s:
		held = s.execute(text("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND owner_publicid LIKE 'I-e-1-%'"),
			{'j': study_job}).scalar()
	assert held == 0
	# And it cannot be claimed until that job is closed: the worker takes the descendant, never the ancestor
	w = Worker(rt, native_delete=lambda ids: None)
	assert w.claim() == s1
	assert job(Session, study_job).owner_epoch is None
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_job SET state = 'purged', owner_epoch = NULL WHERE id = :j"), {'j': s1})
		s.commit()
	assert Worker(rt, native_delete=lambda ids: None).claim() == study_job


# Admission (S-1)

def test_two_requests_together_at_the_limit_do_not_both_pass(Session, ready):
	rt = Runtime(Session, MaxOpenJobs=1)
	make_study(Session, 'f1', series=1, per_series=1)
	make_study(Session, 'f2', series=1, per_series=1)
	outcomes, barrier_ = [], threading.Barrier(2)

	def go(target):
		barrier_.wait()
		try:
			accept(Session, rt, [target])
			outcomes.append('accepted')
		except jobs.Refusal as err:
			outcomes.append(err.reason)

	threads = [threading.Thread(target=go, args=(t,)) for t in ('S-f1', 'S-f2')]
	[t.start() for t in threads]
	[t.join() for t in threads]
	assert sorted(outcomes) == ['accepted', 'admission-limit']


def test_a_repeated_request_at_the_limit_returns_its_job(Session, ready):
	rt = Runtime(Session, MaxOpenJobs=1)
	make_study(Session, 'g1', series=1, per_series=1)
	make_study(Session, 'g2', series=1, per_series=1)
	[(_, first, _)], _ = accept(Session, rt, ['S-g1'])
	with pytest.raises(jobs.Refusal) as err:
		accept(Session, rt, ['S-g2'])
	assert err.value.status == 503 and err.value.retry_after
	[(_, again, _)], _ = accept(Session, rt, ['S-g1'])
	assert again == first


@pytest.mark.parametrize('change, reason', [
	(lambda S: enable_guard(S, enabled=False), 'guard'),
	(lambda S: register_process(S, refusal_active=False), 'refusal of ingest'),
	(lambda S: register_process(S, provider_active=False, provider_reason='self-check-failed'), 'storage provider'),
	(lambda S: register_process(S, storage_identity='b' * 64), 'storage identity'),
	(lambda S: register_process(S, transaction_mode='Serializable'), 'transaction mode'),
])
def test_a_deferred_request_is_refused_while_a_condition_of_activation_fails(Session, ready, change, reason):
	rt = Runtime(Session)
	make_study(Session, 'h', series=1, per_series=1)
	change(Session)
	with pytest.raises(jobs.Refusal) as err:
		accept(Session, rt, ['S-h'])
	assert err.value.status == 503 and err.value.reason == 'not-active' and reason in err.value.message


def test_no_worker_anywhere_is_refused(Session):
	enable_guard(Session)
	try:
		register_process(Session, worker=False)
		rt = Runtime(Session)
		make_study(Session, 'h2', series=1, per_series=1)
		with pytest.raises(jobs.Refusal) as err:
			accept(Session, rt, ['S-h2'])
		assert 'worker' in err.value.message
	finally:
		enable_guard(Session, enabled=False)


# Cancellation and claims

def test_cancel_only_from_accepted_and_the_resource_is_visible_again(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'i', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-i'])
	with Session() as s:
		actions.cancel(s, job_id)
		s.commit()
	assert job(Session, job_id).state == 'cancelled'
	add_resource(Session, 3, 'I-i-after', 'SE-i-0')         # ingest is open again
	with Session() as s:
		with pytest.raises(jobs.Refusal) as err:
			actions.cancel(s, job_id)
	assert err.value.reason == 'not-cancellable'


def test_cancel_racing_a_claim_ends_in_one_consistent_state(Session, ready):
	for n in range(5):
		rt = Runtime(Session)
		make_study(Session, 'j%d' % n, series=1, per_series=1)
		[(_, job_id, _)], _ = accept(Session, rt, ['S-j%d' % n])
		w = Worker(rt, native_delete=lambda ids: None)
		gate = threading.Barrier(2)
		def do_cancel():
			gate.wait()
			try:
				with Session() as s:
					actions.cancel(s, job_id)
					s.commit()
			except jobs.Refusal:
				pass
		def do_claim():
			gate.wait()
			w.claim()
		threads = [threading.Thread(target=do_cancel), threading.Thread(target=do_claim)]
		[t.start() for t in threads]
		[t.join() for t in threads]
		j = job(Session, job_id)
		assert (j.state, j.owner_epoch is None) in (('cancelled', True), ('removing', False)), (j.state, j.owner_epoch)
		with Session() as s:
			s.execute(text("UPDATE sonador_deletion_job SET state = 'purged' WHERE id = :j"), {'j': job_id})
			s.commit()


# Submissions (S-5) and conflicts (S-8)

def test_submission_outcomes_follow_effective_jobs(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'k', series=2, per_series=1)
	make_study(Session, 'k2', series=1, per_series=1)
	results, sub = accept(Session, rt, ['SE-k-0', 'S-k2', 'S-k2'], submission=True)
	assert len(results) == 2                      # repeated identifiers collapsed
	with Session() as s:
		d = jobs.submission_json(s, sub)
	assert d['State'] == 'open' and len(d['Jobs']) == 2
	[(_, study_job, _)], _ = accept(Session, rt, ['S-k'])      # supersedes the series job
	k2 = [r[1] for r in results if r[0] == 'S-k2'][0]
	with Session() as s:
		actions.cancel(s, k2)
		s.execute(text("UPDATE sonador_deletion_job SET state = 'purged' WHERE id = :j"), {'j': study_job})
		s.commit()
		d = jobs.submission_json(s, sub)
	assert d['State'] == 'closed' and d['Outcome'] == 'mixed'
	assert {x['EffectiveJob'] for x in d['Jobs']} == {study_job, k2}


def test_retry_of_a_conflict_with_a_stale_revision_answers_409(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'l', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-l'])
	with Session() as s:
		s.execute(text('''UPDATE sonador_deletion_job SET state = 'conflict', conflict_revision = 2,
			conflict = '{"Revision": 2, "Instances": [{"ID": "I-l-0-0", "Kind": "outside-scope"}]}' WHERE id = :j'''), {'j': job_id})
		s.commit()
	with Session() as s:
		with pytest.raises(jobs.Refusal) as err:
			actions.retry(s, job_id, {'Revision': 1, 'Resolution': 'leave'})
	assert err.value.status == 409 and err.value.reason == 'conflict-changed' and err.value.extra['Conflict']['Revision'] == 2
	with Session() as s:
		actions.retry(s, job_id, {'Revision': 2, 'Resolution': 'leave'})
		s.commit()
	assert job(Session, job_id).state == 'removing'


def test_release_of_a_hold_needs_an_epoch_the_job_holds(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'm', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-m'])
	with Session() as s:
		s.add(deletion_models.DeletionHold(job_id=job_id, epoch='former', step=['I-m-0-0'], late_step='possible'))
		s.commit()
	with Session() as s:
		with pytest.raises(jobs.Refusal) as err:
			actions.release_hold(s, job_id, {'Epoch': 'someone-else'})
	assert err.value.status == 404
	with Session() as s:
		actions.release_hold(s, job_id, {'Epoch': 'former'})
		s.commit()
		h = s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one()
	assert h.released_by == 'operator' and h.released_at is not None


# The guard (S-3)

def test_guard_refuses_at_each_level_and_on_a_dicom_rewrite(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'n', series=1, per_series=1)
	accept(Session, rt, ['S-n'])
	for level, pid, parent in ((2, 'SE-n-new', 'S-n'), (3, 'I-n-new', 'SE-n-0')):
		with pytest.raises(Exception):
			add_resource(Session, level, pid, parent)
	with Session() as s:
		iid = s.execute(text("SELECT internalid FROM resources WHERE publicid = 'I-n-0-0'")).scalar()
	# A new DICOM file for a recorded instance is refused; an attachment of another type is not
	with pytest.raises(Exception):
		with Session() as s:
			s.execute(text("DELETE FROM attachedfiles WHERE id = :i AND filetype = 1"), {'i': iid})
			s.execute(text("INSERT INTO attachedfiles (id, filetype, uuid) VALUES (:i, 1, 'rewritten')"), {'i': iid})
			s.commit()
	with Session() as s:
		s.execute(text("INSERT INTO attachedfiles (id, filetype, uuid) VALUES (:i, 3, 'header-cache')"), {'i': iid})
		s.commit()
	# Moving a row under the resource is refused
	with pytest.raises(Exception):
		with Session() as s:
			s.execute(text("UPDATE resources SET parentid = (SELECT internalid FROM resources WHERE publicid = 'SE-n-0') "
				"WHERE publicid = 'I-n-0-0'"))
			s.commit()


def test_guard_refuses_any_write_outside_read_committed_and_the_trip_sequence_moves(Session, ready):
	with Session() as s:
		before = s.execute(text('SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM sonador_deletion_guard_trip')).scalar()
	e = create_engine(DATABASE_URL, connect_args={'options': '-c search_path=%s' % SCHEMA}, isolation_level='REPEATABLE READ')
	with pytest.raises(Exception) as err:
		with e.begin() as conn:
			conn.execute(text("INSERT INTO resources (resourcetype, publicid) VALUES (0, 'P-rr')"))
	e.dispose()
	assert 'READ COMMITTED' in str(err.value)
	with Session() as s:
		after = s.execute(text('SELECT last_value FROM sonador_deletion_guard_trip')).scalar()
	assert after > before


def test_upload_that_takes_its_lock_first_is_in_the_scope(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'o', series=1, per_series=1)
	with Session() as s:
		series = s.execute(text("SELECT internalid FROM resources WHERE publicid = 'SE-o-0'")).scalar()
	# The upload's transaction, as Orthanc writes it: the instance row, then its DICOM file
	upload = Session()
	iid = upload.execute(text("INSERT INTO resources (resourcetype, publicid, parentid) VALUES (3, 'I-o-inflight', :p) RETURNING internalid"),
		{'p': series}).scalar()
	upload.execute(text("INSERT INTO attachedfiles (id, filetype, uuid) VALUES (:i, 1, 'inflight-file')"), {'i': iid})
	result = {}
	t = threading.Thread(target=lambda: result.update(r=accept(Session, rt, ['S-o'])))
	t.start()
	time.sleep(0.5)
	assert t.is_alive()                          # acceptance waits for the upload's lock
	upload.commit()
	upload.close()
	t.join(10)
	(_, job_id, _), = result['r'][0]
	with Session() as s:
		in_scope = s.execute(text("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND owner_publicid = 'I-o-inflight'"),
			{'j': job_id}).scalar()
	assert in_scope == 1                          # committed before the scope was read: it is in the scope


def test_upload_that_asks_for_its_lock_after_acceptance_is_refused(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'p', series=1, per_series=1)
	acceptance = Session()
	jobs.accept(acceptance, rt, ['S-p'], guard_check=guard.verify)      # holds the exclusive lock until commit
	outcome = {}
	def upload():
		try:
			add_resource(Session, 3, 'I-p-late', 'SE-p-0')
			outcome['r'] = 'stored'
		except Exception as err:
			outcome['r'] = str(err)
	t = threading.Thread(target=upload)
	t.start()
	time.sleep(0.5)
	assert t.is_alive()                          # the guard waits for the acceptance
	acceptance.commit()
	acceptance.close()
	t.join(10)
	assert 'sonador-deletion-guard' in outcome['r']


def test_guard_verification(Session):
	with Session() as s:
		assert guard.verify(s) == (False, 'disabled')
	enable_guard(Session)
	try:
		with Session() as s:
			assert guard.verify(s) == (True, None)
			s.execute(text("UPDATE globalproperties SET value = '11' WHERE property = 4"))
			assert guard.verify(s)[0] is False and 'not one this release has verified' in guard.verify(s)[1]
			s.rollback()
			s.execute(text("CREATE OR REPLACE FUNCTION sonador_deletion_guard() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"))
			assert guard.verify(s) == (False, 'unexpected version')
			s.rollback()
			s.execute(text('DROP TRIGGER sonador_deletion_guard ON resources'))
			assert guard.verify(s) == (False, 'not installed')
			s.rollback()
	finally:
		enable_guard(Session, enabled=False)


def test_guard_cannot_be_disabled_while_a_job_is_open_or_a_process_reports_enable(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'q', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-q'])
	with Session() as s:
		assert guard.disable(s) == (False, 'a deletion job is open')
		s.rollback()
		s.execute(text("UPDATE sonador_deletion_job SET state = 'purged' WHERE id = :j"), {'j': job_id})
		s.commit()
	with Session() as s:
		ok, reason = guard.disable(s)
		assert not ok and 'enabled on' in reason
		s.rollback()
		s.execute(text('UPDATE sonador_deferred_process SET enable = false'))
		s.commit()
	with Session() as s:
		assert guard.disable(s) == (True, None)
		s.commit()
		assert guard.verify(s) == (False, 'disabled')


# The excluded set

def test_orthanc_identifiers_match_the_ones_orthanc_assigns():
	# Values assigned by Orthanc 1.13.0 to an instance stored in the check of V-20/V-21
	P, S = 'HASH1', '1.2.826.0.1.3680043.8.498.58820172428280111674945372130711102739'
	SE = '1.2.826.0.1.3680043.8.498.43764579271093332309159401931823861602'
	assert barrier.instance_resource_ids(P, S, SE) == ('003853e7-eb2f5ce3-74bd3e1a-461b3ef7-ee39f88b',
		'8cd2c226-10540755-2878658c-145de6c3-b3112d2e', 'f6e0a236-17dfaea8-416b1ec8-ac9c96af-8b3b7dae')


def test_excluded_set_refuses_what_it_names_and_reports_staleness(Session, ready):
	rt = Runtime(Session)
	pid = barrier.orthanc_id('PX')
	sid = barrier.orthanc_id('PX', '1.2.3')
	add_resource(Session, 0, pid, files=())
	add_resource(Session, 1, sid, pid, files=())
	accept(Session, rt, [sid])
	now = [100.0]
	ex = barrier.ExcludedSet(Session, refresh_seconds=10, max_age_seconds=30, clock=lambda: now[0])
	assert not ex.active
	ex.load()
	assert ex.active and ex.excludes_instance('PX', '1.2.3', '9.9') and not ex.excludes_instance('PX', '1.2.4', '9.9')
	f = barrier.make_cstore_filter(ex)
	instance = types.SimpleNamespace(GetInstanceSimplifiedJson=lambda: json.dumps({'PatientID': 'PX', 'StudyInstanceUID': '1.2.3', 'SeriesInstanceUID': '4'}))
	assert f(instance) == 0xA700
	now[0] += 31
	assert ex.stale and not ex.active and ex.excludes(sid)    # stale: still refuses what it names


# The worker (S-1, S-2, S-4)

def delete_from_index(Session, store):
	'''	The native delete, as Orthanc does it: index rows and objects go
	'''
	def native(publicids):
		with Session() as s:
			uuids = [r[0] for r in s.execute(text('SELECT a.uuid FROM attachedfiles a JOIN resources r ON r.internalid = a.id '
				'WHERE r.publicid = ANY(:p)'), {'p': list(publicids)})]
			s.execute(text('DELETE FROM resources WHERE publicid = ANY(:p)'), {'p': list(publicids)})
			# Orthanc removes a parent left with no children
			for _ in range(3):
				s.execute(text('DELETE FROM resources r WHERE r.resourcetype < 3 AND NOT EXISTS (SELECT 1 FROM resources c WHERE c.parentid = r.internalid) '
					"AND r.publicid NOT LIKE 'P-keep%'"))
			s.commit()
		for u in uuids:
			store.objects.discard(u)
	return native


def run_until(worker, Session, job_id, states, limit=200):
	for _ in range(limit):
		worker.run_once()
		if job(Session, job_id).state in states:
			return job(Session, job_id)
	return job(Session, job_id)


def test_a_job_runs_to_purged_with_growing_steps(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'w', series=3, per_series=5, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-w'])
	sizes = []
	native = delete_from_index(Session, store)
	w = Worker(rt, native_delete=lambda ids: (sizes.append(len(ids)), native(ids)))
	j = run_until(w, Session, job_id, ('purged',))
	assert j.state == 'purged', (j.state, j.error)
	assert sizes[0] == 1 and sizes[:4] == [1, 2, 4, 8]
	assert sum(sizes) == 15
	with Session() as s:
		assert s.execute(text("SELECT count(*) FROM resources WHERE publicid LIKE '%-w%'")).scalar() == 0
		assert s.execute(text("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND object_state <> 'confirmed'"), {'j': job_id}).scalar() == 0
	assert not store.objects


def test_three_overruns_at_one_instance_fail_the_job_as_storage_slow(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store, StepBudgetMs=10)
	make_study(Session, 'x', series=1, per_series=5, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-x'])
	native = delete_from_index(Session, store)
	w = Worker(rt, native_delete=lambda ids: (time.sleep(0.03), native(ids)))
	j = run_until(w, Session, job_id, ('failed-retryable',))
	assert j.state == 'failed-retryable' and j.reason == 'storage-slow' and j.failed_from == 'removing'
	assert j.retry_at is not None


def test_an_instance_stored_again_moves_the_job_to_conflict(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'y', series=1, per_series=2, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-y'])
	# The recorded instance is replaced (as by delete and store again, with the guard bypassed)
	enable_guard(Session, enabled=False)
	with Session() as s:
		s.execute(text("UPDATE attachedfiles SET uuid = 'replacement' WHERE id = (SELECT internalid FROM resources WHERE publicid = 'I-y-0-0') AND filetype = 1"))
		s.commit()
	enable_guard(Session)
	sent = []
	w = Worker(rt, native_delete=lambda ids: sent.extend(ids))
	j = run_until(w, Session, job_id, ('conflict',))
	assert j.state == 'conflict' and j.conflict['Instances'] == [{'ID': 'I-y-0-0', 'Kind': 'replaced'}]
	assert 'I-y-0-0' not in sent


def test_takeover_places_a_hold_and_the_job_waits_for_it(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'z', series=1, per_series=3, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-z'])
	former = Worker(Runtime(Session, store=store), native_delete=lambda ids: None)
	former.claim()
	with Session() as s:
		# The former owner prepared a step and stalled; its ownership expired
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'executing', generation = 1, step = 1 WHERE job_id = :j "
			"AND owner_publicid = 'I-z-0-0' AND attachment_type = 1"), {'j': job_id})
		s.execute(text("UPDATE sonador_deletion_job SET ownership_expires_at = now() - interval '1 second' WHERE id = :j"), {'j': job_id})
		s.commit()
	native = delete_from_index(Session, store)
	w = Worker(rt, native_delete=native)
	j = run_until(w, Session, job_id, ('purged',), limit=60)
	assert j.state == 'removed'                         # the hold keeps it from purged
	with Session() as s:
		h = s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one()
	assert h.epoch == former.epoch and h.step == ['I-z-0-0'] and h.late_step == 'possible'

	# The former owner returns, finds it lost the job, and reports it did not send its step
	with pytest.raises(Exception):
		former.work(job_id)
	with Session() as s:
		h = s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one()
	assert h.released_by == 'owner' and h.late_step == 'not-sent'
	j = run_until(w, Session, job_id, ('purged',), limit=20)
	assert j.state == 'purged'


def test_a_hold_is_released_by_time_and_kept_when_the_time_cannot_be_read(Session, ready, monkeypatch):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'za', series=1, per_series=1, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-za'])
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	w.claim()
	with Session() as s:
		s.add(deletion_models.DeletionHold(job_id=job_id, epoch='gone', step=[], late_step='possible'))
		s.commit()
	assert run_until(w, Session, job_id, ('purged',), limit=40).state == 'removed'

	# Unreadable: the hold stays
	monkeypatch.setattr(w, 'hold_release_seconds', lambda session: None)
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_hold SET placed_at = now() - interval '2 days' WHERE job_id = :j"), {'j': job_id})
		s.commit()
	assert run_until(w, Session, job_id, ('purged',), limit=5).state == 'removed'

	# Readable, with a value changed while the hold is in place
	monkeypatch.undo()
	with Session() as s:
		s.execute(text("INSERT INTO sonador_server_configuration (key, value) VALUES ('DeferredDelete.TakeoverHoldReleaseSeconds', '3600')"))
		s.commit()
	j = run_until(w, Session, job_id, ('purged',), limit=5)
	assert j.state == 'purged'
	with Session() as s:
		assert s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one().released_by == 'time'


def test_an_object_left_behind_is_removed_and_one_that_cannot_be_fails_the_job(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'zb', series=1, per_series=2, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-zb'])
	native = delete_from_index(Session, store)
	keep = set(store.objects)

	def native_failing_storage(ids):
		native(ids)
		store.objects |= keep                         # Orthanc logged and skipped the storage removal
	w = Worker(rt, native_delete=native_failing_storage)
	j = run_until(w, Session, job_id, ('purged',))
	assert j.state == 'purged' and not store.objects   # removed through the provider after the grace time

	store2 = Store()
	rt2 = Runtime(Session, store=store2)
	make_study(Session, 'zc', series=1, per_series=1, store=store2)
	[(_, job2, _)], _ = accept(Session, rt2, ['S-zc'])
	keep2 = set(store2.objects)
	native2 = delete_from_index(Session, store2)
	store2.fail_removal = True
	w2 = Worker(rt2, native_delete=lambda ids: (native2(ids), store2.objects.update(keep2)))
	j2 = run_until(w2, Session, job2, ('failed-permanent',))
	assert j2.state == 'failed-permanent' and j2.reason == 'storage-removal' and j2.failed_from == 'removed'


def test_two_workers_at_max_running_jobs_claim_one(Session, ready):
	rt = Runtime(Session, MaxRunningJobs=1)
	make_study(Session, 'zd1', series=1, per_series=1)
	make_study(Session, 'zd2', series=1, per_series=1)
	accept(Session, rt, ['S-zd1'])
	accept(Session, rt, ['S-zd2'])
	a, b = Worker(rt, native_delete=lambda ids: None), Worker(Runtime(Session, MaxRunningJobs=1), native_delete=lambda ids: None)
	gate = threading.Barrier(2)
	claimed = []
	def go(w):
		gate.wait()
		claimed.append(w.claim())
	threads = [threading.Thread(target=go, args=(w,)) for w in (a, b)]
	[t.start() for t in threads]
	[t.join() for t in threads]
	assert len([c for c in claimed if c]) == 1


def test_a_worker_claims_only_jobs_of_its_own_store(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'ze', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-ze'])
	other = Worker(Runtime(Session, identity='c' * 64), native_delete=lambda ids: None)
	assert other.claim() is None
	with Session() as s:
		j = s.get(deletion_models.DeletionJob, job_id)
		processes = [dict(worker=True, provider_active=True, storage_identity='c' * 64, hostname='x')]
		assert jobs.waiting_reason(s, j, Runtime(Session), guard.verify, processes) == 'storage-identity'


def test_the_waiting_reason_of_an_open_job_follows_the_workers_of_its_own_store(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'zw', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-zw'])
	other = 'c' * 64

	def worker(identity, active, worker=True):
		return dict(worker=worker, provider_active=active, storage_identity=identity, hostname='x')

	with Session() as s:
		j = s.get(deletion_models.DeletionJob, job_id)
		bound = j.storage_identity
		reason = lambda *processes: jobs.waiting_reason(s, j, Runtime(Session), guard.verify, list(processes))
		# No worker of the bound store, whether the other store's provider is active or not
		assert reason(worker(other, True)) == 'storage-identity'
		assert reason(worker(other, False)) == 'storage-identity'
		# Workers of the bound store
		assert reason(worker(bound, True)) == ''
		assert reason(worker(bound, False)) == 'storage-inactive'
		# The bound store's workers are inactive and another store's are active
		assert reason(worker(bound, False), worker(other, True)) == 'storage-inactive'
		assert reason(worker(bound, True), worker(other, False)) == ''
		# A process that is not a worker counts for neither
		assert reason(worker(bound, True, worker=False)) == 'no-worker'
		assert reason() == 'no-worker'


def test_a_clean_stop_releases_jobs_without_a_hold(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'zf', series=1, per_series=3, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-zf'])
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	w.claim()
	w.stop()
	j = job(Session, job_id)
	assert j.owner_epoch is None and j.ownership_expires_at is None
	w2 = Worker(Runtime(Session, store=store), native_delete=delete_from_index(Session, store))
	assert w2.claim() == job_id
	with Session() as s:
		assert s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).count() == 0


# Review findings on oak-tree/medical-imaging/orthanc-sonador!77

from sqlalchemy.orm import Session as OrmSession
from sonador_orthanc.deferred import worker as worker_module, runtime as runtime_module


class GatedSession(OrmSession):
	'''	A session whose commit waits for a gate, so a test can hold a transaction open at its end
	'''
	gate, reached = None, None

	def commit(self):
		if self.gate is not None:
			self.reached.set()
			self.gate.wait(20)
		super().commit()


def gated(engine):
	gate, reached = threading.Event(), threading.Event()
	cls = type('Gated', (GatedSession,), {'gate': gate, 'reached': reached})
	return sessionmaker(bind=engine, class_=cls), gate, reached


def test_supersession_waits_for_a_claim_in_progress_and_leaves_the_claimed_descendant(engine, Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'sa', series=2, per_series=1)
	[(_, child, _)], _ = accept(Session, rt, ['SE-sa-0'])

	gated_maker, gate, reached = gated(engine)
	w = Worker(Runtime(gated_maker), native_delete=lambda ids: None)
	claimed = {}
	claimer = threading.Thread(target=lambda: claimed.update(id=w.claim()))
	claimer.start()
	assert reached.wait(10)                      # the claim holds the row and has not committed

	accepted = {}
	acceptor = threading.Thread(target=lambda: accepted.update(r=accept(Session, rt, ['S-sa'])))
	acceptor.start()
	time.sleep(0.5)
	assert acceptor.is_alive()                   # the acceptance waits for the descendant's row
	gate.set()
	claimer.join(10)
	acceptor.join(10)
	assert claimed['id'] == child
	(_, parent, created), = accepted['r'][0]
	assert created and parent != child
	c = job(Session, child)
	assert c.state == 'removing' and c.superseded_by is None and c.owner_epoch == w.epoch
	with Session() as s:
		held = s.execute(text("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND owner_publicid LIKE 'I-sa-0-%'"),
			{'j': parent}).scalar()
	assert held == 0                             # the ancestor leaves the claimed descendant's instances to it


def test_a_claim_during_supersession_skips_the_descendant_and_the_ancestor_is_claimed_after(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'sb', series=2, per_series=1)
	[(_, child, _)], _ = accept(Session, rt, ['SE-sb-0'])
	acceptance = Session()
	results, _ = jobs.accept(acceptance, rt, ['S-sb'], guard_check=guard.verify)    # not committed
	parent = results[0][1].id
	w = Worker(rt, native_delete=lambda ids: None)
	claimed = {}
	t = threading.Thread(target=lambda: claimed.update(id=w.claim()))
	t.start()
	t.join(10)
	assert not t.is_alive() and claimed['id'] is None      # the descendant's row is locked: skipped, not waited for
	acceptance.commit()
	acceptance.close()
	assert job(Session, child).state == 'superseded' and job(Session, child).superseded_by == parent
	assert w.claim() == parent


@pytest.mark.parametrize('sent', [False, True], ids=['blocked-before-sending', 'blocked-after-sending'])
def test_a_stop_while_a_step_is_blocked_releases_nothing_and_a_takeover_holds_the_step(Session, ready, sent):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'sd', series=1, per_series=2, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-sd'])
	native = delete_from_index(Session, store)
	entered, release = threading.Event(), threading.Event()

	def blocking(ids):
		if sent:
			native(ids)
		entered.set()
		release.wait(20)

	w = Worker(rt, native_delete=blocking)
	loop = threading.Thread(target=w.run_once)
	loop.start()
	assert entered.wait(10)
	assert w.stop() is False
	j = job(Session, job_id)
	assert j.owner_epoch == w.epoch
	with Session() as s:
		step = [r[0] for r in s.execute(text("SELECT owner_publicid FROM sonador_deletion_object WHERE job_id = :j "
			"AND index_state = 'executing' ORDER BY owner_publicid"), {'j': job_id})]
		assert step
		s.execute(text("UPDATE sonador_deletion_job SET ownership_expires_at = now() - interval '1 second' WHERE id = :j"), {'j': job_id})
		s.commit()
	successor = Worker(Runtime(Session, store=store), native_delete=native)
	assert successor.claim() == job_id
	with Session() as s:
		h = s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one()
	assert h.epoch == w.epoch and h.step == step and h.released_at is None

	release.set()
	loop.join(10)
	with Session() as s:
		h = s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one()
	assert h.released_by == 'owner' and h.late_step == 'sent'     # the former owner reports the step it sent


def test_a_stop_with_a_prepared_step_and_no_recorded_outcome_keeps_the_job(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'se', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-se'])
	w = Worker(rt, native_delete=lambda ids: None)
	w.claim()
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'executing', generation = :g, step = 1 "
			"WHERE job_id = :j AND owner_level = 3"), {'g': w.owned[job_id], 'j': job_id})
		s.commit()
	assert w.stop() is False
	assert job(Session, job_id).owner_epoch == w.epoch


def test_runtime_stop_does_not_release_while_the_worker_thread_is_still_working(Session, ready):
	rt = Runtime(Session, StepBudgetMs=10)
	make_study(Session, 'sf', series=1, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-sf'])
	entered, release = threading.Event(), threading.Event()
	w = Worker(rt, native_delete=lambda ids: (entered.set(), release.wait(30)))
	stop_event = threading.Event()
	loop = runtime_module.Loop('worker', 0.1, w.run_once, stop_event)
	loop.start()
	assert entered.wait(10)
	fake = types.SimpleNamespace(stop_event=stop_event, threads=[loop], settings=rt.settings, worker=w, reconcile_worker=None,
		registry=types.SimpleNamespace(stop=lambda: None), storage=types.SimpleNamespace(provider=None))
	runtime_module.DeferredRuntime.stop(fake)          # joins for 4 x StepBudgetMs + 5 s, then gives up
	assert loop.is_alive()
	assert job(Session, job_id).owner_epoch == w.epoch
	release.set()
	loop.join(10)


def test_a_repeated_request_returns_the_job_after_its_index_rows_are_gone(Session, ready):
	store = Store()
	store.unknown = False
	rt = Runtime(Session, store=store)
	make_study(Session, 'rp', series=2, per_series=1, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-rp'])
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	assert run_until(w, Session, job_id, ('removed',)).state == 'removed'
	with Session() as s:
		assert s.execute(text("SELECT count(*) FROM resources WHERE publicid LIKE '%-rp%'")).scalar() == 0
		assert jobs.resolve(s, 'S-rp')[1].id == job_id            # the single route's lookup
		assert jobs.resolve(s, 'SE-rp-1')[1].id == job_id
	for target in ('S-rp', 'SE-rp-1'):
		[(_, again, created)], _ = accept(Session, rt, [target])
		assert again == job_id and not created
	results, sub = accept(Session, rt, ['S-rp', 'SE-rp-0'], submission=True)
	assert {r[1] for r in results} == {job_id}

	# While a hold keeps the job from purged
	with Session() as s:
		s.add(deletion_models.DeletionHold(job_id=job_id, epoch='former', step=[], late_step='possible'))
		s.commit()
	run_until(w, Session, job_id, ('purged',), limit=5)
	assert job(Session, job_id).state == 'removed'
	[(_, again, _)], _ = accept(Session, rt, ['S-rp'])
	assert again == job_id
	with pytest.raises(jobs.Refusal) as err:
		accept(Session, rt, ['never-stored'])
	assert err.value.status == 404


def test_a_bulk_request_whose_resources_share_one_open_job_links_it_once(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'bs', series=2, per_series=1)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-bs'])
	results, sub = accept(Session, rt, ['SE-bs-0', 'SE-bs-1'], submission=True)
	assert [r[0] for r in results] == ['SE-bs-0', 'SE-bs-1'] and {r[1] for r in results} == {job_id}
	with Session() as s:
		d = jobs.submission_json(s, sub)
	assert [x['ID'] for x in d['Jobs']] == [job_id]


def cache_rows(Session, study, series):
	with Session() as s:
		s.execute(text('INSERT INTO sonador_cache_study (uid) VALUES (:u)'), {'u': study})
		for se in series:
			s.execute(text('INSERT INTO sonador_cache_series (uid, parent_id) VALUES (:u, :p)'), {'u': se, 'p': study})
		s.commit()


def cache_state(Session, table, uid):
	with Session() as s:
		return s.execute(text('SELECT state FROM %s WHERE uid = :u' % table), {'u': uid}).scalar()


def test_cancelling_an_ancestor_keeps_a_descendant_hidden_while_its_job_is_open(Session, ready):
	rt = Runtime(Session)
	make_study(Session, 'cp', series=2, per_series=1)
	cache_rows(Session, 'S-cp', ['SE-cp-0', 'SE-cp-1'])
	[(_, child, _)], _ = accept(Session, rt, ['SE-cp-0'])
	assert Worker(rt, native_delete=lambda ids: None).claim() == child      # removing
	[(_, parent, _)], _ = accept(Session, rt, ['S-cp'])
	assert cache_state(Session, 'sonador_cache_series', 'SE-cp-1') == 'deletion-pending'
	with Session() as s:
		actions.cancel(s, parent)
		s.commit()
	assert cache_state(Session, 'sonador_cache_study', 'S-cp') is None
	assert cache_state(Session, 'sonador_cache_series', 'SE-cp-1') is None
	assert cache_state(Session, 'sonador_cache_series', 'SE-cp-0') == 'deletion-pending'


def test_a_descendant_that_finishes_keeps_its_resource_hidden_while_an_ancestor_job_is_open(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'ah', series=2, per_series=2, store=store)
	cache_rows(Session, 'S-ah', ['SE-ah-0', 'SE-ah-1'])
	[(_, child, _)], _ = accept(Session, rt, ['SE-ah-0'])
	enable_guard(Session, enabled=False)
	extra = add_resource(Session, 3, 'I-ah-extra', 'SE-ah-0')[0]         # outside the recorded scope
	store.objects.add(extra)
	enable_guard(Session)
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	assert run_until(w, Session, child, ('conflict',)).state == 'conflict'

	# The study job waits for the series job (S-5)
	[(_, parent, _)], _ = accept(Session, rt, ['S-ah'])
	with Session() as s:
		j = s.get(deletion_models.DeletionJob, child)
		actions.retry(s, child, {'Revision': j.conflict_revision, 'Resolution': 'leave'})
		s.commit()
	# One step at a time, so that the state is read before the study job is claimed
	for _ in range(200):
		w.run_once()
		if job(Session, child).state == 'purged':
			break
	assert job(Session, child).state == 'purged'
	assert job(Session, parent).state in ('accepted', 'removing')
	# The series keeps an instance, and the open study job still hides it and its sibling
	assert cache_state(Session, 'sonador_cache_series', 'SE-ah-0') == 'deletion-pending'
	assert cache_state(Session, 'sonador_cache_series', 'SE-ah-1') == 'deletion-pending'
	assert cache_state(Session, 'sonador_cache_study', 'S-ah') == 'deletion-pending'


def series_job_ready_to_finish_with_a_retained_instance(Session, tag):
	'''	A series job at `removed` whose conflict was resolved with `leave`: its finish makes the series
		visible again, unless an open job above it still hides it
	'''
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, tag, series=2, per_series=2, store=store)
	cache_rows(Session, 'S-' + tag, ['SE-%s-0' % tag, 'SE-%s-1' % tag])
	[(_, child, _)], _ = accept(Session, rt, ['SE-%s-0' % tag])
	enable_guard(Session, enabled=False)
	store.objects.add(add_resource(Session, 3, 'I-%s-extra' % tag, 'SE-%s-0' % tag)[0])
	enable_guard(Session)
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	assert run_until(w, Session, child, ('conflict',)).state == 'conflict'
	with Session() as s:
		j = s.get(deletion_models.DeletionJob, child)
		actions.retry(s, child, {'Revision': j.conflict_revision, 'Resolution': 'leave'})
		s.commit()
	assert run_until(w, Session, child, ('removed',)).state == 'removed'
	return rt, w, child


def finish_gated(engine, w, child):
	'''	The worker's finish in a thread whose commit waits for the gate
	'''
	gated_maker, gate, reached = gated(engine)
	plain = w.sessionmaker
	w.sessionmaker = gated_maker
	t = threading.Thread(target=w.finish, args=(child,))
	t.start()
	return t, gate, reached, lambda: setattr(w, 'sessionmaker', plain)


@pytest.mark.parametrize('first', ['finish', 'cancel'])
def test_an_ancestor_cancellation_and_a_child_finish_in_either_order_leave_the_child_visible(engine, Session, ready, first):
	rt, w, child = series_job_ready_to_finish_with_a_retained_instance(Session, 'rc' + first[0])
	tag = 'rc' + first[0]
	[(_, parent, _)], _ = accept(Session, rt, ['S-' + tag])
	assert cache_state(Session, 'sonador_cache_series', 'SE-%s-0' % tag) == 'deletion-pending'

	def cancel(maker):
		with maker() as s:
			actions.cancel(s, parent)
			s.commit()

	if first == 'finish':
		t1, gate, reached, restore = finish_gated(engine, w, child)
		assert reached.wait(10)                  # the finish holds its transaction open at commit
		t2 = threading.Thread(target=cancel, args=(Session,))
	else:
		gated_maker, gate, reached = gated(engine)
		t1 = threading.Thread(target=cancel, args=(gated_maker,))
		t1.start()
		assert reached.wait(10)                  # the cancellation holds its transaction open at commit
		t2 = threading.Thread(target=w.finish, args=(child,))
		restore = lambda: None
	t2.start()
	time.sleep(0.5)
	assert t2.is_alive()                         # the second closure waits for the first
	gate.set()
	t1.join(10)
	t2.join(10)
	restore()
	assert job(Session, child).state == 'purged'
	assert job(Session, parent).state == 'cancelled'
	# Both jobs are closed: the series that kept an instance is visible, and so is the study
	assert cache_state(Session, 'sonador_cache_series', 'SE-%s-0' % tag) is None
	assert cache_state(Session, 'sonador_cache_study', 'S-' + tag) is None
	assert cache_state(Session, 'sonador_cache_series', 'SE-%s-1' % tag) is None


@pytest.mark.parametrize('first', ['finish', 'admission'])
def test_a_child_finish_and_an_ancestor_admission_in_either_order_leave_the_child_hidden(engine, Session, ready, first):
	rt, w, child = series_job_ready_to_finish_with_a_retained_instance(Session, 'ra' + first[0])
	tag = 'ra' + first[0]
	admitted = {}

	def admit(maker):
		admitted['r'] = accept(maker, rt, ['S-' + tag])

	if first == 'finish':
		t1, gate, reached, restore = finish_gated(engine, w, child)
		assert reached.wait(10)
		t2 = threading.Thread(target=admit, args=(Session,))
	else:
		gated_maker, gate, reached = gated(engine)
		t1 = threading.Thread(target=admit, args=(gated_maker,))
		t1.start()
		assert reached.wait(10)                  # the admission holds its transaction open at commit
		t2 = threading.Thread(target=w.finish, args=(child,))
		restore = lambda: None
	t2.start()
	time.sleep(0.5)
	assert t2.is_alive()                         # the finish or the admission waits for the other
	gate.set()
	t1.join(10)
	t2.join(10)
	restore()
	assert job(Session, child).state == 'purged'
	[(_, parent, _)], _ = admitted['r']
	assert job(Session, parent).state == 'accepted'
	# The study job is open: the whole study stays hidden, the retained series included
	assert cache_state(Session, 'sonador_cache_series', 'SE-%s-0' % tag) == 'deletion-pending'
	assert cache_state(Session, 'sonador_cache_series', 'SE-%s-1' % tag) == 'deletion-pending'
	assert cache_state(Session, 'sonador_cache_study', 'S-' + tag) == 'deletion-pending'


def test_removed_waits_for_every_cache_and_related_row_of_what_was_removed(Session, ready, monkeypatch):
	# Rows the worker may not remove (here: the repair is switched off) keep the job from removed
	monkeypatch.setattr(worker_module, 'CACHE_ROUNDS_TO_FAIL', 3)
	monkeypatch.setattr(worker_module, 'repair_left_rows', lambda session, job_id: 0)
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'cl', series=2, per_series=1, store=store)
	cache_rows(Session, 'S-cl', ['SE-cl-0', 'SE-cl-1'])
	# A series job: the series owns no attachment, and its cache row is left behind
	[(_, job_id, _)], _ = accept(Session, rt, ['SE-cl-0'])
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	j = run_until(w, Session, job_id, ('removed', 'failed-retryable'))
	assert j.state == 'failed-retryable' and j.reason == 'cache-cleanup'
	assert j.error == 'Rows of removed resources remain in sonador_cache_series'

	# The cache row goes, a comment on the removed series stays
	with Session() as s:
		s.execute(text("DELETE FROM sonador_cache_series WHERE uid = 'SE-cl-0'"))
		s.execute(text("INSERT INTO sonador_series_comment (uid, series_id) VALUES ('c-1', 'SE-cl-0')"))
		actions.retry(s, job_id)
		s.commit()
	j = run_until(w, Session, job_id, ('removed', 'failed-retryable'))
	assert j.state == 'failed-retryable' and j.error == 'Rows of removed resources remain in sonador_series_comment'

	with Session() as s:
		s.execute(text("DELETE FROM sonador_series_comment WHERE uid = 'c-1'"))
		actions.retry(s, job_id)
		s.commit()
	assert run_until(w, Session, job_id, ('purged',)).state == 'purged'
	# What was kept is not checked: the study and the other series stay, with their rows
	assert cache_state(Session, 'sonador_cache_series', 'SE-cl-1') is None
	with Session() as s:
		assert s.execute(text("SELECT count(*) FROM sonador_cache_study WHERE uid = 'S-cl'")).scalar() == 1


def related_rows(Session, levels):
	'''	A cache row and every related row (tags, comments, ACL policies, worklist items) for each
		resource; `levels` is [(cache model, uid, parent uid)], parents first
	'''
	with Session() as s:
		for model, uid, parent in levels:
			row = {'uid': uid}
			if parent is not None:
				row['parent_id'] = parent
			s.execute(model.__table__.insert(), [row])
			for table, column in worker_module.related_tables(model)[1:]:
				t = DbBase.metadata.tables[table]
				values = {column: uid}
				if column != 'uid':
					values['uid'] = str(uuid.uuid4())
				if 'date_tag' in t.columns:
					values.update(date_tag='0008,0020', time_tag='0008,0030')
				s.execute(t.insert(), [values])
		s.commit()


def rows_of(Session, model, uid):
	'''	Tables holding a row of the resource: its cache row or a related row
	'''
	with Session() as s:
		return {table for table, column in worker_module.related_tables(model)
			if s.execute(text('SELECT count(*) FROM %s WHERE %s = :u' % (table, column)), {'u': uid}).scalar()}


def all_tables(model):
	return {t for t, _ in worker_module.related_tables(model)}


def test_rows_left_by_a_former_owner_that_stopped_are_removed_and_its_hold_still_decides(Session, ready):
	'''	The former owner's native call removed an instance from the index, and its process stopped
		before its change callbacks removed the cache rows. The next owner removes them and the job
		reaches removed; the hold keeps it there until it is released; it is purged after that.
	'''
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'kd', series=2, per_series=1, store=store)
	CS, CSE, CI = cache_models.CacheStudy, cache_models.CacheSeries, cache_models.CacheInstance
	related_rows(Session, [(CS, 'S-kd', None), (CSE, 'SE-kd-0', 'S-kd'), (CSE, 'SE-kd-1', 'S-kd'),
		(CI, 'I-kd-0-0', 'SE-kd-0'), (CI, 'I-kd-1-0', 'SE-kd-1')])
	[(_, job_id, _)], _ = accept(Session, rt, ['SE-kd-0'])
	former = Worker(Runtime(Session, store=store), native_delete=lambda ids: None)
	former.claim()
	native = delete_from_index(Session, store)
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'executing', generation = 1, step = 1 WHERE job_id = :j "
			"AND owner_publicid = 'I-kd-0-0' AND attachment_type = 1"), {'j': job_id})
		s.execute(text("UPDATE sonador_deletion_job SET ownership_expires_at = now() - interval '1 second' WHERE id = :j"), {'j': job_id})
		s.commit()
	native(['I-kd-0-0'])                                 # the former owner's call, whose callbacks never ran
	assert rows_of(Session, CI, 'I-kd-0-0') and rows_of(Session, CSE, 'SE-kd-0')

	w = Worker(rt, native_delete=native)
	j = run_until(w, Session, job_id, ('purged', 'failed-retryable', 'conflict'), limit=60)
	assert j.state == 'removed', (j.state, j.reason, j.error)
	assert not rows_of(Session, CI, 'I-kd-0-0') and not rows_of(Session, CSE, 'SE-kd-0')
	# What the job did not remove keeps its rows
	assert rows_of(Session, CI, 'I-kd-1-0') == all_tables(CI)
	assert rows_of(Session, CSE, 'SE-kd-1') == all_tables(CSE)
	assert rows_of(Session, CS, 'S-kd') == all_tables(CS)
	with Session() as s:
		h = s.query(deletion_models.DeletionHold).filter_by(job_id=job_id).one()
	assert h.epoch == former.epoch and h.released_at is None

	# The former process is gone; an operator releases its hold
	with Session() as s:
		actions.release_hold(s, job_id, {'Epoch': former.epoch})
		s.commit()
	j = run_until(w, Session, job_id, ('purged',), limit=40)
	assert j.state == 'purged'
	with Session() as s:
		assert s.execute(text("SELECT count(*) FROM sonador_deletion_object WHERE job_id = :j AND object_state <> 'confirmed'"),
			{'j': job_id}).scalar() == 0


def test_the_repair_keeps_the_rows_of_resources_in_the_index_and_can_be_repeated(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'rp', series=1, per_series=2, store=store)
	CI = cache_models.CacheInstance
	related_rows(Session, [(cache_models.CacheStudy, 'S-rp', None), (cache_models.CacheSeries, 'SE-rp-0', 'S-rp'),
		(CI, 'I-rp-0-0', 'SE-rp-0'), (CI, 'I-rp-0-1', 'SE-rp-0')])
	[(_, job_id, _)], _ = accept(Session, rt, ['SE-rp-0'])
	with Session() as s:
		# Both recorded as removed; only the first is absent from the index
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'index-removed' WHERE job_id = :j AND owner_level = 3"), {'j': job_id})
		s.execute(text("DELETE FROM resources WHERE publicid = 'I-rp-0-0'"))
		s.commit()
	with Session() as s:
		assert worker_module.repair_left_rows(s, job_id) == 1
		s.commit()
	assert not rows_of(Session, CI, 'I-rp-0-0')
	assert rows_of(Session, CI, 'I-rp-0-1') == all_tables(CI)
	with Session() as s:
		assert worker_module.repair_left_rows(s, job_id) == 0
		s.commit()
	assert rows_of(Session, CI, 'I-rp-0-1') == all_tables(CI)


def test_the_repair_cascades_to_no_live_or_out_of_scope_descendant(Session, ready):
	'''	A recorded series absent from the index whose cache still names a child that is live (here: an
		instance stored under another series, with a stale cache link to the removed one). Nothing is
		removed through the series: its child's rows and its own rows stay, and the job waits.
	'''
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'st', series=2, per_series=1, store=store)
	CS, CSE, CI = cache_models.CacheStudy, cache_models.CacheSeries, cache_models.CacheInstance
	related_rows(Session, [(CS, 'S-st', None), (CSE, 'SE-st-0', 'S-st'), (CSE, 'SE-st-1', 'S-st'),
		(CI, 'I-st-0-0', 'SE-st-0'), (CI, 'I-live', 'SE-st-0')])
	add_resource(Session, 3, 'I-live', 'SE-st-1')        # live in the index, under the series the job keeps
	[(_, job_id, _)], _ = accept(Session, rt, ['SE-st-0'])
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'index-removed' WHERE job_id = :j AND owner_publicid = 'I-st-0-0'"), {'j': job_id})
		s.execute(text("DELETE FROM resources WHERE publicid IN ('I-st-0-0', 'SE-st-0')"))
		s.commit()
	with Session() as s:
		assert worker_module.repair_left_rows(s, job_id) == 1          # the absent instance only
		s.commit()
	assert not rows_of(Session, CI, 'I-st-0-0')
	assert rows_of(Session, CI, 'I-live') == all_tables(CI)
	assert rows_of(Session, CSE, 'SE-st-0') == all_tables(CSE)
	with Session() as s:
		assert [r[0] for r in s.execute(worker_module.cleanup_left_sql(), {'job': job_id})], 'the completion check still sees the series'


def test_a_parent_cache_row_created_after_the_lock_found_none_keeps_its_rows_and_child(engine, Session, ready):
	'''	The recorded series is absent from the index and has no cache row, but related rows remain. Right
		after the repair's lock statement finds no cache row, another connection creates the series'
		cache row and a retained child. Nothing of the series or the child is removed.
	'''
	from sqlalchemy import event
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'cc', series=2, per_series=1, store=store)
	CS, CSE, CI = cache_models.CacheStudy, cache_models.CacheSeries, cache_models.CacheInstance
	related_rows(Session, [(CS, 'S-cc', None), (CSE, 'SE-cc-0', 'S-cc'), (CI, 'I-cc-0-0', 'SE-cc-0')])
	[(_, job_id, _)], _ = accept(Session, rt, ['SE-cc-0'])
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'index-removed' WHERE job_id = :j AND owner_publicid = 'I-cc-0-0'"), {'j': job_id})
		s.execute(text("DELETE FROM resources WHERE publicid IN ('I-cc-0-0', 'SE-cc-0')"))
		s.execute(text("DELETE FROM sonador_cache_series WHERE uid = 'SE-cc-0'"))     # the cascade takes the instance row too
		s.commit()
	assert rows_of(Session, CSE, 'SE-cc-0') == all_tables(CSE) - {'sonador_cache_series'}
	fired, armed = [], []

	def lock_seen(conn, cursor, statement, parameters, context, executemany):
		if 'FOR UPDATE' in statement and 'sonador_cache_series' in statement:
			armed.append(True)

	def concurrent(conn, cursor, statement, parameters, context, executemany):
		# Just before the first removal that follows the lock: the series and a retained child appear
		if armed and not fired and statement.lstrip().upper().startswith('DELETE'):
			fired.append(True)
			with engine.begin() as other:
				other.execute(text("INSERT INTO sonador_cache_series (uid, parent_id) VALUES ('SE-cc-0', 'S-cc')"))
				other.execute(text("INSERT INTO sonador_cache_instance (uid, parent_id) VALUES ('I-cc-keep', 'SE-cc-0')"))
	event.listen(engine, 'after_cursor_execute', lock_seen)
	event.listen(engine, 'before_cursor_execute', concurrent)
	try:
		with Session() as s:
			worker_module.repair_left_rows(s, job_id)
			s.commit()
	finally:
		event.remove(engine, 'after_cursor_execute', lock_seen)
		event.remove(engine, 'before_cursor_execute', concurrent)
	assert fired, 'the lock statement was not reached'
	assert rows_of(Session, CSE, 'SE-cc-0') == all_tables(CSE), 'the series created concurrently lost a row'
	with Session() as s:
		assert s.execute(text("SELECT count(*) FROM sonador_cache_instance WHERE uid = 'I-cc-keep'")).scalar() == 1


def test_a_worker_that_lost_the_job_repairs_nothing(Session, ready):
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'lj', series=1, per_series=1, store=store)
	CI = cache_models.CacheInstance
	related_rows(Session, [(cache_models.CacheStudy, 'S-lj', None), (cache_models.CacheSeries, 'SE-lj-0', 'S-lj'), (CI, 'I-lj-0-0', 'SE-lj-0')])
	[(_, job_id, _)], _ = accept(Session, rt, ['S-lj'])
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	assert w.claim() == job_id
	with Session() as s:
		s.execute(text("UPDATE sonador_deletion_object SET index_state = 'index-removed' WHERE job_id = :j AND owner_level = 3"), {'j': job_id})
		s.execute(text("DELETE FROM resources WHERE publicid = 'I-lj-0-0'"))
		s.execute(text('UPDATE sonador_deletion_job SET generation = generation + 1 WHERE id = :j'), {'j': job_id})
		s.commit()
	with pytest.raises(worker_module.LostJob):
		w.complete_index(job_id)
	assert rows_of(Session, CI, 'I-lj-0-0') == all_tables(CI)


def test_a_leave_resolution_accounts_for_attachments_of_retained_parents(Session, ready, monkeypatch):
	monkeypatch.setattr(worker_module, 'CONFIRM_BATCH', 2)
	store = Store()
	rt = Runtime(Session, store=store)
	make_study(Session, 'lv', series=1, per_series=3, store=store)
	[(_, job_id, _)], _ = accept(Session, rt, ['S-lv'])
	enable_guard(Session, enabled=False)
	extra = add_resource(Session, 3, 'I-lv-extra', 'SE-lv-0')[0]         # outside the recorded scope
	store.objects.add(extra)
	enable_guard(Session)
	w = Worker(rt, native_delete=delete_from_index(Session, store))
	j = run_until(w, Session, job_id, ('conflict',))
	assert j.state == 'conflict' and j.conflict['Instances'] == [{'ID': 'I-lv-extra', 'Kind': 'outside-scope'}]
	with Session() as s:
		actions.retry(s, job_id, {'Revision': j.conflict_revision, 'Resolution': 'leave'})
		s.commit()
	j = run_until(w, Session, job_id, ('purged',))
	assert j.state == 'purged', (j.state, j.error)
	with Session() as s:
		rows = dict(s.execute(text("SELECT owner_publicid, object_state FROM sonador_deletion_object WHERE job_id = :j AND owner_level < 3"),
			{'j': job_id}).fetchall())
	assert rows == {'S-lv': 'left'}                  # the study is kept with the instance left, and so is its attachment
	assert extra in store.objects
