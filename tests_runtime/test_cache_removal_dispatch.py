'''	Removal dispatch: Orthanc signals one "deleted" change per removed resource, at that resource's
	level. The cache registers one handler for the change, which cleans the one matching cache table.
'''
import collections, types

import pytest

pytest.importorskip('sqlalchemy')

import orthanc

from sonador_orthanc import cache as sonador_cache
from sonador_orthanc.db.cache import CachePatient, CacheStudy, CacheSeries, CacheInstance
from sonador_orthanc.db.dcmext import CachePatientPrivateTags, CachePatientDatetime, CacheStudyPrivateTags, \
	CacheStudyDatetime, CacheSeriesPrivateTags, CacheSeriesDatetime, CacheInstancePrivateTags, CacheInstanceDatetime
from sonador_orthanc.db.auth import UserPatientAuth, GroupPatientAuth, UserStudyAuth, GroupStudyAuth, \
	UserSeriesAuth, GroupSeriesAuth
from sonador_orthanc.db.comments import ImagingStudyComment, ImagingSeriesComment
from sonador_orthanc.db.worklist import StudyReviewerWorklistItem
from sonador_orthanc.tasks.maintenance import cache as maintenance


RESOURCE_ID = '040c7831-3c20153d-8c6a8798-aa891dd9-2656f28e'

LEVEL_MODELS = (
	(orthanc.ResourceType.PATIENT, CachePatient),
	(orthanc.ResourceType.STUDY, CacheStudy),
	(orthanc.ResourceType.SERIES, CacheSeries),
	(orthanc.ResourceType.INSTANCE, CacheInstance),
)


class RecordingManager:
	'''	Server manager double: keeps the change handlers that `cache.init()` registers.
	'''
	def __init__(self):
		self.callbacks = collections.defaultdict(list)

	def register_serverchange_callback(self, change_type, callback):
		self.callbacks[change_type].append(callback)

	def trigger_serverchange_callback(self, change_type, level, resource):
		for callback in self.callbacks.get(change_type, []):
			callback(change_type, level, resource)

	def create_scheduled_task(self, *args, **kwargs):
		pass

	def register_recurring_task(self, *args, **kwargs):
		pass


@pytest.fixture
def manager():
	m = RecordingManager()
	sonador_cache.init({}, m, None, None)
	return m


@pytest.fixture
def removals(monkeypatch):
	calls = []
	monkeypatch.setattr(maintenance, 'remove_cache_resource',
		lambda sonador_manager, sessionmaker, cachemodel, resource, **kwargs: calls.append((cachemodel, resource, kwargs)))
	return calls


def test_one_handler_is_registered_for_the_deleted_change(manager):
	assert len(manager.callbacks[orthanc.ChangeType.DELETED]) == 1


@pytest.mark.parametrize('level,model', LEVEL_MODELS)
def test_a_deleted_change_runs_one_cleanup_against_the_model_of_its_level(manager, removals, level, model):
	manager.trigger_serverchange_callback(orthanc.ChangeType.DELETED, level, RESOURCE_ID)

	(cachemodel, resource, kwargs), = removals
	assert cachemodel is model and resource == RESOURCE_ID
	assert kwargs['log_previously_deleted'] is False


def test_a_deleted_change_without_a_cache_level_runs_no_cleanup(manager, removals):
	manager.trigger_serverchange_callback(orthanc.ChangeType.DELETED, orthanc.ResourceType.NONE, RESOURCE_ID)
	assert removals == []


@pytest.mark.parametrize('change_type,model', (
	('sonador-patient-delete', CachePatient), ('sonador-study-delete', CacheStudy), ('sonador-series-delete', CacheSeries)))
def test_the_internal_delete_events_still_clean_their_own_model(manager, removals, change_type, model):
	manager.trigger_serverchange_callback(change_type, None, RESOURCE_ID)

	(cachemodel, resource, kwargs), = removals
	assert cachemodel is model and resource == RESOURCE_ID


@pytest.mark.parametrize('model,tables', (
	(CachePatient, { CachePatientPrivateTags, CachePatientDatetime, UserPatientAuth, GroupPatientAuth }),
	(CacheStudy, { CacheStudyPrivateTags, CacheStudyDatetime, ImagingStudyComment, UserStudyAuth, GroupStudyAuth,
		StudyReviewerWorklistItem }),
	(CacheSeries, { CacheSeriesPrivateTags, CacheSeriesDatetime, ImagingSeriesComment, UserSeriesAuth, GroupSeriesAuth }),
	(CacheInstance, { CacheInstancePrivateTags, CacheInstanceDatetime }),
))
def test_related_rows_of_every_kind_are_removed_by_uid(model, tables):
	statements = maintenance.cache_related_row_deletes(model, RESOURCE_ID)

	assert { s.table.name for s in statements } == { t.__tablename__ for t in tables }
	assert len(statements) == len(tables)
	for statement in statements:
		assert list(statement.compile().params.values()) == [RESOURCE_ID]


@pytest.mark.parametrize('model,tables', (
	(CachePatient, { CacheStudyPrivateTags, CacheStudyDatetime, CacheSeriesPrivateTags, CacheSeriesDatetime,
		CacheInstancePrivateTags, CacheInstanceDatetime }),
	(CacheStudy, { CacheSeriesPrivateTags, CacheSeriesDatetime, CacheInstancePrivateTags, CacheInstanceDatetime }),
	(CacheSeries, { CacheInstancePrivateTags, CacheInstanceDatetime }),
	(CacheInstance, set()),
))
def test_descendant_private_tags_and_timestamps_are_removed_with_a_parent(model, tables):
	statements = maintenance.cache_descendant_tag_deletes(model, RESOURCE_ID)

	assert { s.table.name for s in statements } == { t.__tablename__ for t in tables }
	assert len(statements) == len(tables)


def test_related_row_cleanup_matches_the_orm_cascades_it_replaces():
	'''	Bulk statements skip the ORM cascades declared on the cache models. Every table those cascades
		reach must therefore be one the cleanup removes explicitly.
	'''
	for _, model in LEVEL_MODELS:
		cascaded = { r.mapper.local_table.name for r in model.__mapper__.relationships if r.cascade.delete }
		removed = { s.table.name for s in maintenance.cache_related_row_deletes(model, RESOURCE_ID) }

		assert cascaded <= removed, model.__name__


class FailingSession:
	def __enter__(self):
		return self

	def __exit__(self, *exc):
		return False

	def execute(self, *args, **kwargs):
		raise RuntimeError('connection lost')

	def query(self, *args, **kwargs):
		raise RuntimeError('connection lost')


@pytest.mark.parametrize('model', (CachePatient, CacheStudy, CacheSeries, CacheInstance, None))
def test_a_cleanup_failure_is_logged_and_not_raised(model, caplog):
	assert maintenance.remove_cache_resource(None, FailingSession, model, RESOURCE_ID) is None
	assert 'Unable to remove resource "%s"' % RESOURCE_ID in caplog.text
