'''	Resource DELETE view: the session that resolves the resource is closed, and its connection back
	in the pool, before `orthanc.RestApiDelete()` runs. GET still reads with an open session. The
	status codes and bodies of both methods are those of the previous release.
'''
import json, types

import pytest

sqlalchemy = pytest.importorskip('sqlalchemy')

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.exc import UnmappedClassError
from sqlalchemy.pool import QueuePool

import orthanc

from sonador_orthanc.db.base import AutoDbBase
from sonador_orthanc.db.internal import Resource, ORTHANCDB_PATIENT_TYPE, ORTHANCDB_STUDY_TYPE, ORTHANCDB_SERIES_TYPE
from sonador_orthanc.cache.web.patient import SonadorPatientResourceView
from sonador_orthanc.cache.web.study import SonadorStudyResourceView
from sonador_orthanc.cache.web.series import SonadorSeriesResourceView
from sonador_orthanc.web import resource as resource_views


PATIENT_ID = 'e14e52ab-78a124d8-0a206024-1dce4ef3-d61d2a5a'
STUDY_ID = 'd9201206-e12b9943-398036a9-40598dc5-3ce650ae'
SERIES_ID = '17b8095a-8c3128f8-54351810-b064af85-8909589b'
MISSING_ID = '00000000-00000000-00000000-00000000-00000000'

VIEWS = (
	(SonadorPatientResourceView, 'patients', PATIENT_ID),
	(SonadorStudyResourceView, 'studies', STUDY_ID),
	(SonadorSeriesResourceView, 'series', SERIES_ID),
)

ORTHANC_SCHEMA = (
	'CREATE TABLE changes (seq BIGINT PRIMARY KEY, changetype INTEGER, internalid BIGINT, '
		'resourcetype INTEGER, date VARCHAR(64))',
	'CREATE TABLE resources (internalid BIGINT PRIMARY KEY, resourcetype INTEGER NOT NULL, '
		'publicid VARCHAR(64) NOT NULL, parentid BIGINT REFERENCES resources(internalid))',
	'CREATE TABLE dicomidentifiers (id BIGINT NOT NULL REFERENCES resources(internalid), '
		'taggroup INTEGER NOT NULL, tagelement INTEGER NOT NULL, value TEXT, '
		'PRIMARY KEY (id, taggroup, tagelement))',
)


@pytest.fixture(scope='module')
def engine(tmp_path_factory):
	'''	A file database behind a real connection pool, so that checkouts can be observed
	'''
	engine = create_engine('sqlite:///%s' % tmp_path_factory.mktemp('index').joinpath('index.db'),
		poolclass=QueuePool, pool_size=2, max_overflow=0)

	with engine.begin() as conn:
		for statement in ORTHANC_SCHEMA:
			conn.execute(text(statement))
		conn.execute(text('INSERT INTO resources VALUES (1, :t, :p, NULL)'), { 't': ORTHANCDB_PATIENT_TYPE, 'p': PATIENT_ID })
		conn.execute(text('INSERT INTO resources VALUES (2, :t, :p, 1)'), { 't': ORTHANCDB_STUDY_TYPE, 'p': STUDY_ID })
		conn.execute(text('INSERT INTO resources VALUES (3, :t, :p, 2)'), { 't': ORTHANCDB_SERIES_TYPE, 'p': SERIES_ID })

	try:
		inspect(Resource)
	except (NoInspectionAvailable, UnmappedClassError):
		AutoDbBase.prepare(autoload_with=engine)

	return engine


@pytest.fixture
def checkouts(engine):
	'''	Pool checkout and checkin events, in order
	'''
	log = []
	on_checkout = lambda *args: log.append('checkout')
	on_checkin = lambda *args: log.append('checkin')
	event.listen(engine, 'checkout', on_checkout)
	event.listen(engine, 'checkin', on_checkin)
	yield log
	event.remove(engine, 'checkout', on_checkout)
	event.remove(engine, 'checkin', on_checkin)


class Output:
	def __init__(self):
		self.status = None
		self.body = None
		self.headers = {}

	def SetHttpHeader(self, key, value):
		self.headers[key] = value

	def SendHttpStatus(self, status, body):
		self.status, self.body = status, body

	def AnswerBuffer(self, body, mtype):
		self.status, self.body = 200, body


def make_view(view_class, base, uid, engine):
	view = view_class(sonador_manager=types.SimpleNamespace(), sessionmaker=sessionmaker(bind=engine))
	view.uri = '/%s/%s' % (base, uid)
	view.request = { 'method': 'DELETE', 'headers': {}, 'get': {} }
	view.output = Output()
	view.GET = {}
	view.init_sonador_resource_mixin()
	return view


def call(view, method):
	getattr(view, method)(view.output, view.uri, view.request)
	return view.output.status, json.loads(view.output.body)


@pytest.mark.parametrize('view_class,base,uid', VIEWS)
def test_no_connection_is_checked_out_while_the_native_delete_runs(monkeypatch, engine, checkouts, view_class, base, uid):
	seen = {}

	def native_delete(url):
		seen['url'] = url
		seen['checked_out'] = engine.pool.checkedout()
		seen['events'] = len(checkouts)
		return None

	monkeypatch.setattr(orthanc, 'RestApiDelete', native_delete, raising=False)
	status, body = call(make_view(view_class, base, uid, engine), 'delete')

	assert (status, body) == (200, {})
	assert seen['url'] == '/%s/%s' % (base, uid)
	assert seen['checked_out'] == 0

	# One checkout to resolve the resource, returned before the call, and none after it
	assert checkouts[:seen['events']] == ['checkout', 'checkin']
	assert checkouts[seen['events']:] == []


def test_the_delete_method_receives_only_copied_identifiers(monkeypatch, engine):
	received = {}
	view = make_view(SonadorStudyResourceView, 'studies', STUDY_ID, engine)
	original = view.delete_resource

	def delete_resource(session, resource, *args, **kwargs):
		received.update(session=session, resource=resource)
		return original(session, resource, *args, **kwargs)

	delete_resource.releases_session = True
	monkeypatch.setattr(view, 'delete_resource', delete_resource)
	monkeypatch.setattr(orthanc, 'RestApiDelete', lambda url: None, raising=False)
	call(view, 'delete')

	assert received['session'] is None
	assert received['resource'] == resource_views.ResolvedResource(2, STUDY_ID, ORTHANCDB_STUDY_TYPE)


def test_the_native_response_body_is_returned(monkeypatch, engine):
	body = json.dumps({ 'RemainingAncestor': { 'ID': PATIENT_ID, 'Path': '/patients/%s' % PATIENT_ID, 'Type': 'Patient' } })
	monkeypatch.setattr(orthanc, 'RestApiDelete', lambda url: body, raising=False)

	assert call(make_view(SonadorStudyResourceView, 'studies', STUDY_ID, engine), 'delete') == (200, json.loads(body))


@pytest.mark.parametrize('view_class,base,uid', VIEWS)
def test_a_native_delete_failure_answers_the_500_body(monkeypatch, engine, checkouts, view_class, base, uid):
	def native_delete(url):
		raise Exception('Unknown resource')

	monkeypatch.setattr(orthanc, 'RestApiDelete', native_delete, raising=False)
	status, body = call(make_view(view_class, base, uid, engine), 'delete')

	assert status == 500
	assert body == { 'error': 'Unable to delete resource uid=%s due to a server error. Error:\nUnknown resource' % uid,
		'status': 'fail' }
	assert engine.pool.checkedout() == 0


@pytest.mark.parametrize('method', ('delete', 'get'))
def test_a_missing_resource_answers_the_404_body(monkeypatch, engine, method):
	monkeypatch.setattr(orthanc, 'RestApiDelete', lambda url: pytest.fail('no native call for a missing resource'), raising=False)
	monkeypatch.setattr(orthanc, 'RestApiGet', lambda url: pytest.fail('no native call for a missing resource'), raising=False)

	status, body = call(make_view(SonadorStudyResourceView, 'studies', MISSING_ID, engine), method)

	assert status == 404
	assert body == { 'error': 'Resource uid=%s does not exist' % MISSING_ID, 'status': 'fail' }


def test_get_reads_with_the_session_open(monkeypatch, engine):
	seen = {}
	view = make_view(SonadorPatientResourceView, 'patients', PATIENT_ID, engine)

	def resource_json(session, resource, *args, response=None, **kwargs):
		seen.update(session=session, resource=resource, checked_out=engine.pool.checkedout())
		return { 'ID': resource.publicid }

	monkeypatch.setattr(view, 'orthanc_resource_json', resource_json)

	assert call(view, 'get') == (200, { 'ID': PATIENT_ID })
	assert seen['session'] is not None and seen['checked_out'] == 1
	assert isinstance(seen['resource'], Resource)


def test_a_get_failure_answers_the_500_body(monkeypatch, engine):
	def native_get(url):
		raise Exception('Unknown resource')

	monkeypatch.setattr(orthanc, 'RestApiGet', native_get, raising=False)
	status, body = call(make_view(SonadorStudyResourceView, 'studies', STUDY_ID, engine), 'get')

	assert status == 500
	assert body == { 'error': 'Unable to retrieve resource uid=%s. Error:\nUnknown resource' % STUDY_ID, 'status': 'fail' }
