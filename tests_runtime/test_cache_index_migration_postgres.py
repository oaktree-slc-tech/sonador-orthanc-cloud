'''	Migration e4b7d1a9c3f5 against PostgreSQL: indexes built where missing, valid ones kept, an
	interrupted concurrent build recovered, an unexpected definition refused, and writes accepted
	while a build is in progress. Runs in a schema of its own in the scratch database:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, importlib.util, threading, time

import pytest

sqlalchemy = pytest.importorskip('sqlalchemy')
pytest.importorskip('alembic')

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

SCHEMA = 'sonador_test_migration'
MIGRATION = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
	'alembic', 'versions', 'e4b7d1a9c3f5_cache_parent_indexes.py')

# The cache tables as the release before this migration creates them: no index on parent_id
TABLES = (
	'CREATE TABLE sonador_cache_patient (uid VARCHAR(64) PRIMARY KEY)',
	'CREATE TABLE sonador_cache_study (uid VARCHAR(64) PRIMARY KEY, '
		'parent_id VARCHAR(64) REFERENCES sonador_cache_patient(uid) ON DELETE CASCADE)',
	'CREATE TABLE sonador_cache_series (uid VARCHAR(64) PRIMARY KEY, '
		'parent_id VARCHAR(64) REFERENCES sonador_cache_study(uid) ON DELETE CASCADE)',
	'CREATE TABLE sonador_cache_instance (uid VARCHAR(64) PRIMARY KEY, '
		'parent_id VARCHAR(64) REFERENCES sonador_cache_series(uid) ON DELETE CASCADE)',
)

INDEXES = ('ix_sonador_cache_study_parent_id', 'ix_sonador_cache_series_parent_id', 'ix_sonador_cache_instance_parent_id')


def load_migration():
	spec = importlib.util.spec_from_file_location('cache_parent_indexes', MIGRATION)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


migration = load_migration()


@pytest.fixture
def engine():
	engine = create_engine(DATABASE_URL, connect_args={ 'options': '-c search_path=%s' % SCHEMA })
	with engine.begin() as conn:
		conn.execute(text('DROP SCHEMA IF EXISTS %s CASCADE' % SCHEMA))
		conn.execute(text('CREATE SCHEMA %s' % SCHEMA))
		for statement in TABLES:
			conn.execute(text(statement))
		conn.execute(text("INSERT INTO sonador_cache_patient VALUES ('p')"))
		conn.execute(text("INSERT INTO sonador_cache_study VALUES ('s', 'p')"))
		conn.execute(text("INSERT INTO sonador_cache_series VALUES ('x', 's')"))
		conn.execute(text("INSERT INTO sonador_cache_instance SELECT 'i' || n, 'x' FROM generate_series(1, 1000) n"))

	yield engine

	with engine.begin() as conn:
		conn.execute(text('DROP SCHEMA IF EXISTS %s CASCADE' % SCHEMA))
	engine.dispose()


def run(engine, step='upgrade'):
	with engine.connect() as conn:
		with Operations.context(MigrationContext.configure(conn)):
			getattr(migration, step)()


def indexes(engine):
	'''	name -> (oid, valid) for the migration's indexes in the test schema
	'''
	with engine.connect() as conn:
		return { r.relname: (r.oid, r.indisvalid) for r in conn.execute(text(
			'SELECT c.relname, c.oid, i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid '
			'WHERE c.relnamespace = CAST(:schema AS regnamespace) AND c.relname = ANY(:names)'),
			{ 'schema': SCHEMA, 'names': list(INDEXES) }) }


def plan(engine, query):
	with engine.connect() as conn:
		conn.execute(text('SET enable_seqscan = off'))
		return '\n'.join(r[0] for r in conn.execute(text('EXPLAIN ' + query)))


def test_missing_indexes_are_built_valid(engine):
	assert indexes(engine) == {}

	run(engine)

	built = indexes(engine)
	assert set(built) == set(INDEXES)
	assert all(valid for _, valid in built.values())
	assert 'ix_sonador_cache_instance_parent_id' in plan(engine, "SELECT 1 FROM sonador_cache_instance WHERE parent_id = 'x'")


def test_existing_valid_indexes_are_kept(engine):
	run(engine)
	before = indexes(engine)

	run(engine)

	assert indexes(engine) == before


def interrupted_build(engine):
	'''	Start a concurrent build of the instance index while another transaction holds a write on the
		table, and cancel it by statement timeout while it waits. Returns the latency of an insert
		made from a third connection while the build was in progress.
	'''
	blocker = engine.connect()
	tx = blocker.begin()
	blocker.execute(text("INSERT INTO sonador_cache_instance VALUES ('blocker', 'x')"))

	failed = {}
	def build():
		with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
			conn.execute(text("SET statement_timeout = '3s'"))
			try:
				conn.execute(text('CREATE INDEX CONCURRENTLY ix_sonador_cache_instance_parent_id '
					'ON sonador_cache_instance (parent_id)'))
			except OperationalError as err:
				failed['error'] = err

	builder = threading.Thread(target=build)
	builder.start()
	time.sleep(1)

	with engine.connect() as writer:
		writer.execute(text("SET lock_timeout = '2s'"))
		started = time.monotonic()
		with writer.begin():
			writer.execute(text("INSERT INTO sonador_cache_instance VALUES ('during-build', 'x')"))
		latency = time.monotonic() - started

	builder.join()
	tx.rollback()
	blocker.close()

	assert 'statement timeout' in str(failed.get('error'))
	return latency


def test_writes_continue_while_an_index_builds(engine):
	assert interrupted_build(engine) < 1.0


def test_an_interrupted_build_is_dropped_and_built_again(engine):
	interrupted_build(engine)
	(invalid_oid, valid), = indexes(engine).values()
	assert valid is False

	run(engine)

	built = indexes(engine)
	assert set(built) == set(INDEXES) and all(valid for _, valid in built.values())
	assert built['ix_sonador_cache_instance_parent_id'][0] != invalid_oid


def test_an_index_with_another_definition_is_refused(engine):
	with engine.begin() as conn:
		conn.execute(text('CREATE INDEX ix_sonador_cache_instance_parent_id ON sonador_cache_instance (uid)'))

	with pytest.raises(RuntimeError, match='ix_sonador_cache_instance_parent_id.*unexpected definition'):
		run(engine)

	# The study and series indexes built before the refusal are valid; the foreign index is untouched
	built = indexes(engine)
	assert built['ix_sonador_cache_study_parent_id'][1] and built['ix_sonador_cache_series_parent_id'][1]
	with engine.connect() as conn:
		assert conn.execute(text("SELECT pg_get_indexdef(CAST('ix_sonador_cache_instance_parent_id' AS regclass))")).scalar() \
			.endswith('(uid)')


@pytest.mark.parametrize('column', ('parent_id COLLATE "C"', 'parent_id varchar_pattern_ops', 'parent_id DESC'))
def test_an_index_with_another_collation_or_operator_class_is_refused_and_kept(engine, column):
	'''	A valid index of the expected name on `parent_id`, but with a collation, operator class or
		order the model does not declare, is refused and left in place. Model-equivalent indexes that
		already exist, as `create_all` builds them, are kept unchanged.
	'''
	with engine.begin() as conn:
		conn.execute(text('CREATE INDEX ix_sonador_cache_study_parent_id ON sonador_cache_study (parent_id)'))
		conn.execute(text('CREATE INDEX ix_sonador_cache_series_parent_id ON sonador_cache_series (parent_id)'))
		conn.execute(text('CREATE INDEX ix_sonador_cache_instance_parent_id ON sonador_cache_instance (%s)' % column))

	before = indexes(engine)
	with engine.connect() as conn:
		definition = conn.execute(text(
			"SELECT pg_get_indexdef(CAST('ix_sonador_cache_instance_parent_id' AS regclass))")).scalar()

	with pytest.raises(RuntimeError, match='ix_sonador_cache_instance_parent_id.*unexpected definition'):
		run(engine)

	assert indexes(engine) == before
	with engine.connect() as conn:
		assert conn.execute(text(
			"SELECT pg_get_indexdef(CAST('ix_sonador_cache_instance_parent_id' AS regclass))")).scalar() == definition


def test_downgrade_drops_the_indexes_and_upgrade_restores_them(engine):
	run(engine)
	run(engine, 'downgrade')
	assert indexes(engine) == {}

	run(engine)
	assert set(indexes(engine)) == set(INDEXES)
