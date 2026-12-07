'''	The storage provider's self-check against PostgreSQL (oak-tree/medical-imaging/orthanc-sonador#67
	FR-5; S-12 of oak-tree/medical-imaging/imaging-development-env#108, as clarified in
	oak-tree/medical-imaging/imaging-development-env#106 note 52230).

	The Orthanc index is reduced to `resources` and `attachedfiles`; the provider is a double whose
	answers, and whose effect on the index while it answers, each case sets:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, threading, uuid

import pytest

pytest.importorskip('sqlalchemy')

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from sonador_orthanc.storage import service as storage_service
from sonador_orthanc.storage.base import ObjectState, STATE_PRESENT, STATE_ABSENT, STATE_UNKNOWN
from sonador_orthanc.storage.service import StorageService, REASON_SELF_CHECK, SELF_CHECK_MAX_EXAMINED


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

SCHEMA = 'sonador_test_self_check'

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
	e = create_engine(DATABASE_URL, connect_args={'options': '-c search_path=%s' % SCHEMA})
	with e.begin() as conn:
		for statement in INDEX_DDL:
			conn.execute(text(statement))
	yield e
	e.dispose()
	root = create_engine(DATABASE_URL)
	with root.begin() as conn:
		conn.execute(text('DROP SCHEMA IF EXISTS %s CASCADE' % SCHEMA))
	root.dispose()


class CountingSessions:
	'''	The sessionmaker of the service under test; it counts the sessions open at any time, so that a
		provider call can check that none is held across it
	'''
	def __init__(self, engine, fail=False):
		self.factory = sessionmaker(bind=engine)
		self.open = 0
		self.fail = fail
		self.lock = threading.Lock()

	def __call__(self):
		if self.fail:
			raise RuntimeError('the index cannot be read')
		owner = self

		class Tracked:
			def __enter__(self):
				with owner.lock:
					owner.open += 1
				self.session = owner.factory()
				return self.session

			def __exit__(self, *exc):
				self.session.close()
				with owner.lock:
					owner.open -= 1
				return False
		return Tracked()


@pytest.fixture
def sessions(engine):
	with engine.begin() as conn:
		conn.execute(text('TRUNCATE resources, attachedfiles CASCADE'))
	return CountingSessions(engine)


def index(sessions, count):
	'''	`count` attachments, the last the most recent. @returns their UUIDs, most recent first
	'''
	out = []
	with sessions.factory() as s:
		for _ in range(count):
			u = str(uuid.uuid4())
			rid = s.execute(text("INSERT INTO resources (resourcetype, publicid) VALUES (3, :p) RETURNING internalid"),
				{'p': str(uuid.uuid4())}).scalar()
			s.execute(text('INSERT INTO attachedfiles (id, filetype, uuid) VALUES (:id, 1, :u)'), {'id': rid, 'u': u})
			out.append(u)
		s.commit()
	return list(reversed(out))


def unindex(sessions, u):
	with sessions.factory() as s:
		s.execute(text('DELETE FROM resources WHERE internalid IN (SELECT id FROM attachedfiles WHERE uuid = :u)'), {'u': u})
		s.commit()


class Provider:
	'''	@param answer: answer(uuid) -> state, default present
		@param during: during(uuid), called while the store is asked, before the answer
	'''
	def __init__(self, sessions, answer=None, during=None, listing_fails=False):
		self.sessions, self.answer, self.during, self.listing_fails = sessions, answer, during, listing_fails
		self.asked, self.listed, self.open_during = [], 0, []

	def names(self, u, atype):
		return [u]

	def stat(self, names):
		self.open_during.append(self.sessions.open)
		out = []
		for n in names:
			self.asked.append(n)
			if self.during:
				self.during(n)
			out.append(ObjectState(n, self.answer(n) if self.answer else STATE_PRESENT))
		return out

	def list_page(self, after, limit=1000):
		self.listed += 1
		if self.listing_fails:
			err = RuntimeError('listing refused')
			err.reason = 'AccessDenied'
			raise err
		return []


def check(sessions, provider):
	'''	A service with this provider, its configuration and pacing left out: only the self-check runs
	'''
	s = StorageService.__new__(StorageService)
	s.sessionmaker, s.provider, s.registry = sessions, provider, None
	s._lock = threading.Lock()
	s._checked = s._check_ok = False
	s._check_reason = None
	s.self_check_at = s.self_check_detail = None
	ok = s.self_check()
	return ok, s


def test_recent_attachments_found_pass(sessions):
	uuids = index(sessions, 8)
	provider = Provider(sessions)
	ok, s = check(sessions, provider)
	assert ok and s.self_check_detail is None
	assert provider.asked == uuids[:5]
	assert set(provider.open_during) == {0}, 'a session was held across a provider call'


def test_a_sample_removed_during_the_check_is_replaced_and_the_check_passes(sessions):
	uuids = index(sessions, 8)
	raced = uuids[1]
	provider = Provider(sessions, answer=lambda u: STATE_ABSENT if u == raced else STATE_PRESENT,
		during=lambda u: unindex(sessions, u) if u == raced else None)
	ok, s = check(sessions, provider)
	assert ok, s.self_check_detail
	# Five confirmed: the four others and the next recent one in place of the removed sample
	assert provider.asked == uuids[:6]
	assert set(provider.open_during) == {0}


def test_an_absent_attachment_still_indexed_fails(sessions):
	uuids = index(sessions, 8)
	missing = uuids[2]
	provider = Provider(sessions, answer=lambda u: STATE_ABSENT if u == missing else STATE_PRESENT)
	ok, s = check(sessions, provider)
	assert not ok and s._check_reason == REASON_SELF_CHECK
	assert s.self_check_detail['Attachment'] == missing


@pytest.mark.parametrize('state', [STATE_UNKNOWN, 'refused'])
def test_an_unknown_or_refused_answer_fails_without_reading_the_index_again(sessions, state):
	uuids = index(sessions, 8)
	provider = Provider(sessions, answer=lambda u: state if u == uuids[0] else STATE_PRESENT,
		during=lambda u: unindex(sessions, u))
	ok, s = check(sessions, provider)
	assert not ok
	assert s.self_check_detail['Attachment'] == uuids[0]


def test_samples_that_keep_leaving_the_index_exhaust_the_check(sessions):
	index(sessions, SELF_CHECK_MAX_EXAMINED + 10)
	provider = Provider(sessions, answer=lambda u: STATE_ABSENT, during=lambda u: unindex(sessions, u))
	ok, s = check(sessions, provider)
	assert not ok
	assert s.self_check_detail['Exhausted'] == SELF_CHECK_MAX_EXAMINED
	assert len(provider.asked) == SELF_CHECK_MAX_EXAMINED
	assert provider.listed == 0


@pytest.mark.parametrize('listing_fails', [False, True])
def test_an_empty_index_needs_a_listing(sessions, listing_fails):
	provider = Provider(sessions, listing_fails=listing_fails)
	ok, s = check(sessions, provider)
	assert provider.listed == 1 and provider.asked == []
	assert ok is (not listing_fails)


@pytest.mark.parametrize('listing_fails', [False, True])
def test_an_index_emptied_during_the_check_needs_a_listing(sessions, listing_fails):
	index(sessions, 3)
	provider = Provider(sessions, answer=lambda u: STATE_ABSENT, during=lambda u: unindex(sessions, u), listing_fails=listing_fails)
	ok, s = check(sessions, provider)
	assert len(provider.asked) == 3 and provider.listed == 1
	assert ok is (not listing_fails)
	if listing_fails:
		assert len(s.self_check_detail['LeftTheIndex']) == 3


@pytest.mark.parametrize('listing_fails', [False, True])
def test_an_index_emptied_after_a_confirmed_sample_needs_a_listing(sessions, listing_fails):
	uuids = index(sessions, 3)
	first = uuids[0]
	# The most recent is found and stays indexed until it has been confirmed; then it and the others
	# leave the index while they are checked
	def during(u):
		if u != first:
			unindex(sessions, first)
			unindex(sessions, u)
	provider = Provider(sessions, answer=lambda u: STATE_PRESENT if u == first else STATE_ABSENT, during=during,
		listing_fails=listing_fails)
	ok, s = check(sessions, provider)
	assert provider.asked == uuids and provider.listed == 1
	assert ok is (not listing_fails)
	if listing_fails:
		assert s.self_check_detail['Confirmed'] == 1


@pytest.mark.parametrize('listing_fails', [False, True])
def test_an_index_filled_after_an_empty_sampling_read_still_needs_the_store(sessions, listing_fails, monkeypatch):
	'''	The sampling read finds the index empty; an upload then adds an attachment before the final read.
		Nothing was confirmed, so the check still has to ask the store: a listing
	'''
	provider = Provider(sessions, listing_fails=listing_fails)
	reads = []
	original = StorageService._recent

	def recent(self, count, skip):
		rows = original(self, count, skip)
		reads.append(len(rows))
		if len(reads) == 1:
			index(sessions, 1)                   # the upload, after the first read has ended
		return rows
	monkeypatch.setattr(StorageService, '_recent', recent)
	ok, s = check(sessions, provider)
	assert reads[0] == 0
	with sessions.factory() as session:
		assert session.execute(text('SELECT count(*) FROM attachedfiles')).scalar() == 1, 'the index did not fill'
	assert provider.listed == 1 and provider.asked == []
	assert ok is (not listing_fails)


def test_a_failed_index_read_fails(engine):
	sessions = CountingSessions(engine, fail=True)
	provider = Provider(sessions)
	ok, s = check(sessions, provider)
	assert not ok and 'Index' in s.self_check_detail
	assert provider.asked == [] and provider.listed == 0
