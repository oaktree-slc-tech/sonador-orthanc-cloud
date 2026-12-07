'''	The migrations of server configuration, storage providers and deletion jobs against the models:
	`alembic upgrade` from the current head and a fresh `create_all` produce the same tables, columns,
	defaults, indexes and constraints; and the downgrades remove them again. Each side is built in a
	schema of its own in the scratch database:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, importlib.util, re

import pytest

pytest.importorskip('sqlalchemy')
pytest.importorskip('alembic')

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

from sonador_orthanc.db import deferred, deletion, configuration


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

VERSIONS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'alembic', 'versions')
MIGRATIONS = ('7c3e91a5d2b4_server_configuration.py', '2b8f4d6a0c13_storage_identity_and_process_registry.py',
	'5d9a2c7e4f61_deletion_jobs.py')
MODELS = (configuration.ServerConfiguration, deferred.StorageIdentity, deferred.DeferredPacing, deferred.DeferredProcess,
	deletion.DeletionSubmission, deletion.DeletionJob, deletion.DeletionSubmissionJob, deletion.DeletionObject, deletion.DeletionResource,
	deletion.DeletionHold)


def load(name):
	spec = importlib.util.spec_from_file_location(name[:-3], os.path.join(VERSIONS, name))
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


# The cache tables as the current head leaves them, reduced to what the migration touches
CACHE_TABLES = ('CREATE TABLE sonador_cache_patient (uid VARCHAR(64) PRIMARY KEY)',
	'CREATE TABLE sonador_cache_study (uid VARCHAR(64) PRIMARY KEY, parent_id VARCHAR(64))',
	'CREATE TABLE sonador_cache_series (uid VARCHAR(64) PRIMARY KEY, parent_id VARCHAR(64))')


def engine_for(schema):
	return create_engine(DATABASE_URL, connect_args={'options': '-c search_path=%s' % schema})


def reset(schema, cache_tables=False):
	e = create_engine(DATABASE_URL)
	with e.begin() as conn:
		conn.execute(text('DROP SCHEMA IF EXISTS %s CASCADE' % schema))
		conn.execute(text('CREATE SCHEMA %s' % schema))
		if cache_tables:
			for statement in CACHE_TABLES:
				conn.execute(text(statement.replace('CREATE TABLE ', 'CREATE TABLE %s.' % schema)))
	e.dispose()


def new_tables_only(description):
	columns, indexes, constraints = description
	keep = lambda name: not name.startswith('sonador_cache_')
	return ([c for c in columns if keep(c[0])], [i for i in indexes if 'sonador_cache_' not in i],
		[c for c in constraints if keep(c[0])])


def describe(schema):
	e = create_engine(DATABASE_URL)
	with e.connect() as conn:
		columns = [tuple(r)[:5] + (re.sub(r"nextval\('[^']+'", "nextval(seq", tuple(r)[5] or ''),) for r in conn.execute(text(
			'SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default '
			'FROM information_schema.columns WHERE table_schema = :s ORDER BY 1, 2'), {'s': schema})]
		indexes = sorted(re.sub(r'\b%s\.' % schema, '', r[0]) for r in conn.execute(text(
			'SELECT indexdef FROM pg_indexes WHERE schemaname = :s'), {'s': schema}))
		constraints = sorted((r[0], r[1], re.sub(r'\b%s\.' % schema, '', r[2])) for r in conn.execute(text('''
			SELECT c.conrelid::regclass::text, c.contype, pg_get_constraintdef(c.oid)
			FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace WHERE n.nspname = :s'''), {'s': schema}))
	e.dispose()
	return columns, indexes, [(re.sub(r'^%s\.' % schema, '', t), k, d) for t, k, d in constraints]


def test_migrations_and_models_produce_the_same_tables():
	reset('sonador_test_mig', cache_tables=True)
	reset('sonador_test_meta')

	e = engine_for('sonador_test_mig')
	with e.begin() as conn:
		ops = Operations(MigrationContext.configure(conn))
		for name in MIGRATIONS:
			module = load(name)
			module.op = ops
			module.upgrade()
	e.dispose()

	e = engine_for('sonador_test_meta')
	deferred.DbBase.metadata.create_all(e, tables=[m.__table__ for m in MODELS])
	e.dispose()

	full = describe('sonador_test_mig')
	mig, meta = new_tables_only(full), describe('sonador_test_meta')

	# The cache tables gain the projected state, nullable
	state = {c[0]: c for c in full[0] if c[1] == 'state' and c[0].startswith('sonador_cache_')}
	assert set(state) == {'sonador_cache_patient', 'sonador_cache_study', 'sonador_cache_series'}
	assert all(c[2] == 'character varying' and c[3] == 32 and c[4] == 'YES' for c in state.values())
	from sonador_orthanc.db.cache import CachePatient, CacheStudy, CacheSeries
	assert all(m.__table__.c.state.nullable and m.__table__.c.state.type.length == 32 for m in (CachePatient, CacheStudy, CacheSeries))
	assert mig[0] == meta[0], 'columns differ'
	assert mig[1] == meta[1], 'indexes differ'
	assert mig[2] == meta[2], 'constraints differ'
	assert {t for t, *_ in mig[0]} == {m.__tablename__ for m in MODELS}


def test_downgrades_remove_the_tables():
	reset('sonador_test_mig', cache_tables=True)
	e = engine_for('sonador_test_mig')
	with e.begin() as conn:
		ops = Operations(MigrationContext.configure(conn))
		modules = [load(n) for n in MIGRATIONS]
		for m in modules:
			m.op = ops
			m.upgrade()
		for m in reversed(modules):
			m.downgrade()
	e.dispose()
	columns, indexes, constraints = describe('sonador_test_mig')
	assert {c[0] for c in columns} == {'sonador_cache_patient', 'sonador_cache_study', 'sonador_cache_series'}
	assert not any(c[1] == 'state' for c in columns)


def test_migration_chain_starts_at_the_current_head():
	revisions = [load(n) for n in MIGRATIONS]
	assert revisions[0].down_revision == 'e4b7d1a9c3f5'
	for prev, cur in zip(revisions, revisions[1:]):
		assert cur.down_revision == prev.revision


# Storage reconciliation (oak-tree/medical-imaging/orthanc-sonador#68): after the guard migration

RECONCILE_MIGRATION = '6a1f3c9e2d84_storage_reconciliation.py'


def test_reconciliation_migration_and_models_produce_the_same_tables():
	from sonador_orthanc.db import reconcile
	models = (reconcile.ReconcileRun, reconcile.ReconcileObject)
	for schema in ('sonador_test_mig', 'sonador_test_meta'):
		reset(schema)
		e = engine_for(schema)
		deferred.DbBase.metadata.create_all(e, tables=[deferred.StorageIdentity.__table__])
		e.dispose()

	e = engine_for('sonador_test_mig')
	with e.begin() as conn:
		module = load(RECONCILE_MIGRATION)
		module.op = Operations(MigrationContext.configure(conn))
		module.upgrade()
	e.dispose()
	e = engine_for('sonador_test_meta')
	deferred.DbBase.metadata.create_all(e, tables=[m.__table__ for m in models])
	e.dispose()

	mig, meta = describe('sonador_test_mig'), describe('sonador_test_meta')
	assert mig[0] == meta[0], 'columns differ'
	assert mig[1] == meta[1], 'indexes differ'
	assert mig[2] == meta[2], 'constraints differ'
	assert any('uq_sonador_storage_reconcile_unfinished' in i and 'UNIQUE' in i for i in mig[1])
	for schema in ('sonador_test_mig', 'sonador_test_meta'):
		e = create_engine(DATABASE_URL)
		with e.connect() as conn:
			assert conn.execute(text('''SELECT collation_name FROM information_schema.columns WHERE table_schema = :s
				AND table_name = 'sonador_storage_reconcile_object' AND column_name = 'name' '''), {'s': schema}).scalar() == 'C'
		e.dispose()

	e = engine_for('sonador_test_mig')
	with e.begin() as conn:
		module.op = Operations(MigrationContext.configure(conn))
		module.downgrade()
	e.dispose()
	assert {c[0] for c in describe('sonador_test_mig')[0]} == {'sonador_storage_identity'}


def test_reconciliation_migration_follows_the_guard():
	assert load(RECONCILE_MIGRATION).down_revision == load('9e4c1b7a3d58_deletion_guard.py').revision
	heads = {load(n).revision for n in os.listdir(VERSIONS) if n.endswith('.py')} - \
		{load(n).down_revision for n in os.listdir(VERSIONS) if n.endswith('.py')}
	assert heads == {load(RECONCILE_MIGRATION).revision}
