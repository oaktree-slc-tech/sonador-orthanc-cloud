'''	Cache removal against PostgreSQL: related rows, empty-parent cleanup, siblings and unrelated
	resources, repeated and out-of-order notifications, re-upload, statement counts, and the use
	of the `parent_id` indexes by the cascade.

	The tests need a scratch PostgreSQL database whose Sonador tables they may drop and create:

	    SONADOR_TEST_DATABASE_URL=postgresql+psycopg2://... python3 -m pytest tests_runtime
'''
import os, collections, itertools, uuid

import pytest

sqlalchemy = pytest.importorskip('sqlalchemy')

from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.orm import sessionmaker

import orthanc

from sonador_orthanc import cache as sonador_cache
from sonador_orthanc.db.base import DbBase
from sonador_orthanc.db.cache import CachePatient, CacheStudy, CacheSeries, CacheInstance
from sonador_orthanc.tasks.maintenance import cache as maintenance


DATABASE_URL = os.environ.get('SONADOR_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='SONADOR_TEST_DATABASE_URL is not set')

LEVELS = {
	CachePatient: orthanc.ResourceType.PATIENT, CacheStudy: orthanc.ResourceType.STUDY,
	CacheSeries: orthanc.ResourceType.SERIES, CacheInstance: orthanc.ResourceType.INSTANCE,
}


def related_models(model):
	return [s.table for s in maintenance.cache_related_row_deletes(model, '')]


def related_key(table):
	'''	Column of a related table that holds the UID of the cache resource
	'''
	for name in ('resource', 'study_id', 'series_id', 'uid'):
		if name in table.columns:
			return table.columns[name]


def sonador_tables():
	return [t for t in DbBase.metadata.sorted_tables if t.name.startswith('sonador_')]


def uid():
	return str(uuid.uuid4())


@pytest.fixture(scope='module')
def engine():
	engine = create_engine(DATABASE_URL)
	DbBase.metadata.drop_all(engine, tables=sonador_tables())
	DbBase.metadata.create_all(engine, tables=sonador_tables())
	yield engine
	DbBase.metadata.drop_all(engine, tables=sonador_tables())
	engine.dispose()


@pytest.fixture
def db(engine):
	'''	Empty Sonador tables before each test
	'''
	with engine.begin() as conn:
		conn.execute(text('TRUNCATE %s' % ', '.join(t.name for t in sonador_tables())))
	return engine


@pytest.fixture
def handler(db):
	'''	The "deleted" change handler, as `cache.init()` registers it
	'''
	registered = collections.defaultdict(list)
	manager = type('Manager', (), {
		'register_serverchange_callback': lambda self, t, c: registered[t].append(c),
		'create_scheduled_task': lambda self, *a, **k: None,
		'register_recurring_task': lambda self, *a, **k: None,
	})()
	sonador_cache.init({}, manager, db, sessionmaker(bind=db))

	callback, = registered[orthanc.ChangeType.DELETED]
	return lambda model, resource: callback(orthanc.ChangeType.DELETED, LEVELS[model], resource)


class Archive:
	'''	Cache rows for a patient > studies > series > instances tree, with every kind of related row
	'''
	def __init__(self, engine):
		self.engine = engine
		self.rows = []
		self.related = []

	def add(self, model, resource, parent=None):
		row = { 'uid': resource }
		if parent is not None:
			row['parent_id'] = parent
		self.rows.append((model, row))

		for table in related_models(model):
			key = related_key(table)
			values = { key.name: resource }
			if key.name != 'uid':
				values['uid'] = uid()
			if 'date_tag' in table.columns:
				values.update(date_tag='0008,0020', time_tag='0008,0030')
			self.related.append((table, values))
		return resource

	def patient(self, studies):
		p = self.add(CachePatient, uid())
		return p, [self.study(p, series) for series in studies]

	def study(self, patient, series):
		s = self.add(CacheStudy, uid(), patient)
		return s, [self.series(s, n) for n in series]

	def series(self, study, instances):
		sx = self.add(CacheSeries, uid(), study)
		return sx, [self.add(CacheInstance, uid(), sx) for _ in range(instances)]

	def save(self):
		with self.engine.begin() as conn:
			for model, rows in itertools.groupby(self.rows, key=lambda r: r[0]):
				conn.execute(model.__table__.insert(), [r for _, r in rows])
			for table, rows in itertools.groupby(sorted(self.related, key=lambda r: r[0].name), key=lambda r: r[0]):
				conn.execute(table.insert(), [r for _, r in rows])
			conn.execute(text('ANALYZE'))
		return self


def remaining(engine, resource):
	'''	Tables still holding a row for the resource, either as the cache row or as a related row
	'''
	found = set()
	with engine.connect() as conn:
		for model in LEVELS:
			if conn.execute(select(model.__table__.c.uid).where(model.__table__.c.uid == resource)).first():
				found.add(model.__tablename__)
			for table in related_models(model):
				if conn.execute(select(func.count()).select_from(table).where(related_key(table) == resource)).scalar():
					found.add(table.name)
	return found


def tree(study):
	'''	(study, series, instances) identifiers of a study tuple built by Archive
	'''
	s, series = study
	return s, [sx for sx, _ in series], [i for _, instances in series for i in instances]


def orthanc_order(study, series_only=None):
	'''	The "deleted" changes Orthanc signals for a study (or one of its series): instances, then
		series, then the study
	'''
	s, series_ids, _ = tree(study)
	changes = []
	for sx, instances in study[1]:
		if series_only and sx != series_only:
			continue
		changes += [(CacheInstance, i) for i in instances] + [(CacheSeries, sx)]
	return changes if series_only else changes + [(CacheStudy, s)]


def test_series_removal_keeps_siblings_and_unrelated_resources(db, handler):
	archive = Archive(db)
	patient, (study, sibling_study) = archive.patient([[3, 2], [2]])
	other_patient, (other_study,) = archive.patient([[2]])
	archive.save()

	(removed_series, removed_instances), (kept_series, kept_instances) = study[1]
	for model, resource in orthanc_order(study, series_only=removed_series):
		handler(model, resource)

	for resource in [removed_series] + removed_instances:
		assert remaining(db, resource) == set(), resource

	for resource in [patient, study[0], kept_series] + kept_instances + list(itertools.chain.from_iterable(
			[s] + sx + i for s, sx, i in (tree(sibling_study), tree(other_study)))) + [other_patient]:
		assert remaining(db, resource), resource


@pytest.mark.parametrize('order', ('orthanc', 'parents-first', 'repeated'))
def test_study_removal_cleans_every_row_in_any_order(db, handler, order):
	archive = Archive(db)
	patient, (study, sibling_study) = archive.patient([[3, 2], [2]])
	archive.save()

	changes = orthanc_order(study)
	if order == 'parents-first':
		changes = list(reversed(changes))
	elif order == 'repeated':
		changes = changes + changes

	for model, resource in changes:
		handler(model, resource)

	s, series_ids, instance_ids = tree(study)
	for resource in [s] + series_ids + instance_ids:
		assert remaining(db, resource) == set(), resource

	# The patient keeps its other study, so it stays
	sibling = tree(sibling_study)
	assert remaining(db, patient) == { 'sonador_cache_patient' } | { t.name for t in related_models(CachePatient) }
	for resource in [sibling[0]] + sibling[1] + sibling[2]:
		assert remaining(db, resource), resource


def test_removing_the_last_study_removes_the_patient_and_its_acl(db, handler):
	archive = Archive(db)
	patient, (study,) = archive.patient([[2]])
	archive.save()

	# Orthanc signals the patient as well, but the patient goes with its last study even without it
	for model, resource in orthanc_order(study):
		handler(model, resource)

	assert remaining(db, patient) == set()


def test_reupload_finds_no_stale_permissions_or_metadata(db, handler):
	archive = Archive(db)
	patient, (study,) = archive.patient([[2]])
	archive.save()

	for model, resource in orthanc_order(study) + [(CachePatient, patient)]:
		handler(model, resource)

	# A new upload with the same identifiers indexes the cache rows only
	s, series_ids, instance_ids = tree(study)
	with db.begin() as conn:
		conn.execute(CachePatient.__table__.insert(), [{ 'uid': patient }])
		conn.execute(CacheStudy.__table__.insert(), [{ 'uid': s, 'parent_id': patient }])
		conn.execute(CacheSeries.__table__.insert(), [{ 'uid': sx, 'parent_id': s } for sx in series_ids])
		conn.execute(CacheInstance.__table__.insert(), [{ 'uid': i, 'parent_id': series_ids[0] } for i in instance_ids])

	for model, resource in [(CachePatient, patient), (CacheStudy, s)] + [(CacheSeries, sx) for sx in series_ids] \
			+ [(CacheInstance, i) for i in instance_ids]:
		assert remaining(db, resource) == { model.__tablename__ }, resource


TAG_TABLES = { 'sonador_cache_%s_%s' % (level, kind) for level in ('patient', 'study', 'series', 'instance')
	for kind in ('private', 'datetime') }


@pytest.mark.parametrize('level', ('study', 'patient'))
def test_removing_only_a_parent_removes_the_descendants_tags(db, handler, level):
	'''	The admin and ghost-sync paths remove only the parent, and a lost notification leaves the
		same state: the cascade removes the descendants' cache rows, and their private-tag and
		timestamp rows must go with them. Their ACL and comment rows stay for their own removal.
	'''
	archive = Archive(db)
	patient, (study, sibling_study) = archive.patient([[3, 2], [2]])
	other_patient, (other_study,) = archive.patient([[2]])
	archive.save()

	if level == 'study':
		handler(CacheStudy, study[0])
		removed, kept = [study], [sibling_study, other_study]
	else:
		handler(CachePatient, patient)
		removed, kept = [study, sibling_study], [other_study]

	user_rows = { CacheStudy: { 'sonador_auth_user_study', 'sonador_auth_group_study', 'sonador_study_comment',
		'sonador_worklist_reviewer_study_workitem' } }

	for s, series_ids, instance_ids in map(tree, removed):
		assert remaining(db, s) == (set() if level == 'study' else user_rows[CacheStudy])
		for resource in series_ids + instance_ids:
			assert not remaining(db, resource) & (TAG_TABLES | { 'sonador_cache_series', 'sonador_cache_instance' }), resource
		for sx in series_ids:
			assert remaining(db, sx) == { 'sonador_auth_user_series', 'sonador_auth_group_series', 'sonador_series_comment' }

	for s, series_ids, instance_ids in map(tree, kept):
		for resource in [s] + series_ids + instance_ids:
			assert remaining(db, resource) & TAG_TABLES, resource
	assert remaining(db, other_patient) & TAG_TABLES


def test_reupload_after_a_parent_only_removal_finds_no_stale_timestamps(db, handler):
	archive = Archive(db)
	patient, (study, sibling_study) = archive.patient([[2], [1]])
	archive.save()

	handler(CacheStudy, study[0])

	# The new upload is indexed without the timestamp tag the earlier one carried
	s, series_ids, instance_ids = tree(study)
	with db.begin() as conn:
		conn.execute(CacheStudy.__table__.insert(), [{ 'uid': s, 'parent_id': patient }])
		conn.execute(CacheSeries.__table__.insert(), [{ 'uid': sx, 'parent_id': s } for sx in series_ids])
		conn.execute(CacheInstance.__table__.insert(), [{ 'uid': i, 'parent_id': series_ids[0] } for i in instance_ids])

	for resource in series_ids + instance_ids:
		assert not remaining(db, resource) & TAG_TABLES, resource


@pytest.fixture
def statements(db):
	log = { 'statements': [], 'commits': 0 }
	on_execute = lambda conn, cursor, statement, *args: log['statements'].append(statement)
	def on_commit(conn):
		log['commits'] += 1

	event.listen(db, 'before_cursor_execute', on_execute)
	event.listen(db, 'commit', on_commit)
	yield log
	event.remove(db, 'before_cursor_execute', on_execute)
	event.remove(db, 'commit', on_commit)


@pytest.mark.parametrize('model,count', (
	# The cache row and its related rows (two for an instance, four for a patient), plus two
	# statements per descendant level for the descendants' private tags and timestamps
	(CacheInstance, 3), (CachePatient, 5 + 6),
	# Plus the read of the parent before removal and the check for remaining siblings
	(CacheSeries, 8 + 2), (CacheStudy, 9 + 4),
))
def test_each_removal_issues_a_fixed_number_of_statements_and_one_commit(db, handler, statements, model, count):
	archive = Archive(db)
	patient, (study, sibling_study) = archive.patient([[1, 1], [1]])
	archive.save()

	# Each resource keeps a sibling, so no parent is removed after it
	s, series_ids, instance_ids = tree(study)
	resource = { CacheInstance: instance_ids[0], CacheSeries: series_ids[0], CacheStudy: s, CachePatient: patient }[model]

	statements.update(statements=[], commits=0)
	handler(model, resource)

	assert len(statements['statements']) == count, statements['statements']
	assert statements['commits'] == 1


def test_removing_a_series_row_cascades_through_the_instance_index(db):
	'''	A representative archive: 40 series of 500 instances. Removing one series row must reach its
		instances, and the sibling check must count them, by index rather than by scanning the table.
	'''
	archive = Archive(db)
	_, studies = archive.patient([[500] * 4] * 10)
	archive.save()

	series_id, instance_ids = studies[0][1][0]
	with db.connect() as conn:
		with conn.begin() as tx:
			conn.execute(CacheSeries.__table__.delete().where(CacheSeries.__table__.c.uid == series_id))
			conn.execute(select(func.count()).select_from(CacheInstance.__table__)
				.where(CacheInstance.__table__.c.parent_id == series_id))
			scans = conn.execute(text("SELECT seq_scan, idx_scan, n_tup_del FROM pg_stat_xact_user_tables "
				"WHERE relname = 'sonador_cache_instance'")).mappings().one()
			tx.rollback()

	assert scans['n_tup_del'] == len(instance_ids)
	assert scans['seq_scan'] == 0 and scans['idx_scan'] >= 2

	with db.connect() as conn:
		plan = '\n'.join(r[0] for r in conn.execute(text(
			'EXPLAIN SELECT 1 FROM sonador_cache_instance WHERE parent_id = :p'), { 'p': series_id }))
	assert 'ix_sonador_cache_instance_parent_id' in plan, plan


@pytest.mark.parametrize('level', ('series', 'study'))
def test_descendant_tag_rows_are_removed_by_index(db, level):
	'''	Removing the descendants' tag rows of a series (500 instances) or a study (2,000) reads the
		instance and tag tables by index, not by scanning them
	'''
	archive = Archive(db)
	_, studies = archive.patient([[500] * 4] * 10)
	archive.save()

	study_id, series = studies[0]
	model, resource, expected = (CacheSeries, series[0][0], 500) if level == 'series' else (CacheStudy, study_id, 2000)
	tables = ('sonador_cache_instance', 'sonador_cache_instance_private', 'sonador_cache_instance_datetime')

	with db.connect() as conn:
		with conn.begin() as tx:
			for statement in maintenance.cache_descendant_tag_deletes(model, resource):
				conn.execute(statement)
			scans = { r.relname: r for r in conn.execute(text(
				'SELECT relname, seq_scan, n_tup_del FROM pg_stat_xact_user_tables WHERE relname = ANY(:t)'),
				{ 't': list(tables) }) }
			tx.rollback()

	assert all(scans[t].seq_scan == 0 for t in tables), { t: scans[t].seq_scan for t in tables }
	assert scans['sonador_cache_instance_private'].n_tup_del == expected
	assert scans['sonador_cache_instance_datetime'].n_tup_del == expected
