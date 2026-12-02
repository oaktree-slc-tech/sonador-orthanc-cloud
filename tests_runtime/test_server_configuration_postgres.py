'''	Server configuration against PostgreSQL (oak-tree/medical-imaging/orthanc-sonador#65): the default
	of an unset key, set and reset, each refusal, a read through a second session after a change,
	and the administrator check of the routes. Needs a scratch database:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, json, types

import pytest

pytest.importorskip('sqlalchemy')

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from sonador_orthanc import configuration as server_configuration
from sonador_orthanc.db.base import DbBase
from sonador_orthanc.db.configuration import ServerConfiguration
from sonador_orthanc.web.configuration import ConfigurationListView, ConfigurationKeyView


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

KEY = server_configuration.TAKEOVER_HOLD_RELEASE_SECONDS


@pytest.fixture(scope='module')
def engine():
	engine = create_engine(DATABASE_URL)
	ServerConfiguration.__table__.drop(engine, checkfirst=True)
	ServerConfiguration.__table__.create(engine)
	yield engine
	ServerConfiguration.__table__.drop(engine, checkfirst=True)
	engine.dispose()


@pytest.fixture
def Session(engine):
	with engine.begin() as conn:
		conn.execute(text('TRUNCATE sonador_server_configuration'))
	return sessionmaker(bind=engine)


class Output:
	def __init__(self):
		self.status, self.body = None, None

	def SetHttpHeader(self, key, value):
		pass

	def SendHttpStatus(self, status, body):
		self.status, self.body = status, body

	def AnswerBuffer(self, body, mtype):
		self.status, self.body = 200, body


class ImageServer:
	def admin_verify_user_credentials(self, key, value):
		raise ConnectionError('Sonador refused the credential')


class Manager:
	'''	A Sonador manager whose introspection always fails: a request without a resolved user has no
		established identity
	'''
	def get_internal_imageserver(self):
		return ImageServer()


ADMIN = types.SimpleNamespace(is_superuser=True, _objectdata={'username': 'admin', 'pk': 1})
STAFF = types.SimpleNamespace(is_superuser=False, _objectdata={'username': 'staff', 'pk': 2})


def call(view_class, Session, method, uri, user=None, body=None, headers=None):
	output = Output()
	request = {'method': method, 'headers': headers or {}, 'get': {}}
	if user is not None:
		request['user'] = user
	if body is not None:
		request['body'] = json.dumps(body).encode()
	view_class.as_view(sonador_manager=Manager(), sessionmaker=Session)(output, uri, **request)
	return output.status or 200, json.loads(output.body) if output.body else None


def test_unset_key_reads_as_its_default(Session):
	with Session() as s:
		assert server_configuration.read_value(s, KEY) == 86400
	status, body = call(ConfigurationKeyView, Session, 'GET', '/sonador/configuration/' + KEY, ADMIN)
	assert status == 200
	assert body == {'Key': KEY, 'Value': 86400, 'Default': 86400, 'Minimum': 3600, 'Maximum': None,
		'IsSet': False, 'UpdatedAt': None, 'UpdatedBy': None}


def test_set_is_seen_by_a_second_session_and_reset_returns_the_default(Session):
	status, body = call(ConfigurationKeyView, Session, 'PUT', '/sonador/configuration/' + KEY, ADMIN, {'Value': 7200})
	assert status == 200 and body['Value'] == 7200 and body['IsSet'] and body['UpdatedBy'] == 'admin' and body['UpdatedAt']
	# Another session (another instance on the same database) reads it with no restart
	with Session() as other:
		assert server_configuration.read_value(other, KEY) == 7200

	status, body = call(ConfigurationKeyView, Session, 'DELETE', '/sonador/configuration/' + KEY, ADMIN)
	assert status == 200 and body['Value'] == 86400 and not body['IsSet']
	assert body['UpdatedAt'] is None and body['UpdatedBy'] is None
	with Session() as other:
		assert server_configuration.read_value(other, KEY) == 86400


def test_list_returns_every_declared_key(Session):
	status, body = call(ConfigurationListView, Session, 'GET', '/sonador/configuration', ADMIN)
	assert status == 200 and [k['Key'] for k in body] == sorted(server_configuration.DECLARED)


@pytest.mark.parametrize('value', ['7200', 7200.5, True, None, 3599, -1])
def test_wrong_type_or_below_the_limit_answers_400_and_writes_nothing(Session, value):
	status, body = call(ConfigurationKeyView, Session, 'PUT', '/sonador/configuration/' + KEY, ADMIN, {'Value': value})
	assert status == 400
	assert body['Reason'] == 'invalid-value'
	assert ('at least 3600' in body['Message'])
	with Session() as s:
		assert s.query(ServerConfiguration).count() == 0


def test_undeclared_key_answers_404(Session):
	for method, body in (('GET', None), ('PUT', {'Value': 1}), ('DELETE', None)):
		status, answer = call(ConfigurationKeyView, Session, method, '/sonador/configuration/DeferredDelete.Nope', ADMIN, body)
		assert status == 404 and answer['Reason'] == 'unknown-key'
	with Session() as s:
		assert s.query(ServerConfiguration).count() == 0


@pytest.mark.parametrize('body', [{}, {'Value': 7200, 'Other': 1}, [7200]])
def test_malformed_body_answers_400(Session, body):
	status, answer = call(ConfigurationKeyView, Session, 'PUT', '/sonador/configuration/' + KEY, ADMIN, body)
	assert status == 400 and answer['Reason'] == 'invalid-body'


@pytest.mark.parametrize('method', ['GET', 'PUT', 'DELETE'])
def test_a_user_who_is_not_an_administrator_is_refused(Session, method):
	status, body = call(ConfigurationKeyView, Session, method, '/sonador/configuration/' + KEY, STAFF,
		{'Value': 7200} if method == 'PUT' else None)
	assert status == 403 and body['Reason'] == 'forbidden'
	with Session() as s:
		assert s.query(ServerConfiguration).count() == 0


def test_a_caller_whose_identity_cannot_be_established_is_refused(Session):
	status, body = call(ConfigurationListView, Session, 'GET', '/sonador/configuration', None,
		headers={'authorization': 'api-token abc'})
	assert status == 403
	status, body = call(ConfigurationListView, Session, 'GET', '/sonador/configuration', None)
	assert status == 403


def test_reader_gets_an_error_when_the_database_cannot_be_reached():
	broken = sessionmaker(bind=create_engine('postgresql+psycopg2://nobody:x@127.0.0.1:9/none'))
	with pytest.raises(Exception):
		with broken() as s:
			server_configuration.read_value(s, KEY)
