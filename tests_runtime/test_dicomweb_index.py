'''	DICOMweb index endpoints (orthanc-sonador#66): the shared DICOM-UID base views define no HTTP
	handlers, the operation log reports each step and its transaction, the study view keeps going
	past a failing series, and the repair helpers keep mtime and private-tag values as specified.
	The endpoints themselves are exercised against a running server by sonador-client's
	ftests/tests_index.py.
'''
import datetime, json

import pytest

import client.apisettings as gcapicodes

from sonador_orthanc.db.cache import CachePatient, CacheStudy, CacheSeries
from sonador_orthanc.tasks.maintenance import cache as maintenance
from sonador_orthanc.web import index as index_views
from sonador_orthanc.web.dcmresource import DicomResourceBaseView, DicomResourceRedirectView
from sonador_orthanc.web.download import StudyDICOMDownloadView, SeriesDICOMDownloadView
from sonador_orthanc.web.manage import StudyDICOMManageView, SeriesDICOMManageView
from sonador_orthanc.web.index import IndexOperationLog, StudyDICOMIndexView, SeriesDICOMIndexView


STUDY_UID = '1.2.826.0.1.3680043.8.498.1'
STUDY_ID = 'd9201206-e12b9943-398036a9-40598dc5-3ce650ae'
PATIENT_ID = 'e14e52ab-78a124d8-0a206024-1dce4ef3-d61d2a5a'
SERIES_IDS = ('17b8095a-8c3128f8-54351810-b064af85-8909589b', '27b8095a-8c3128f8-54351810-b064af85-8909589b',
	'37b8095a-8c3128f8-54351810-b064af85-8909589b')


class FakeOutput:
	'''	Records what a view sends
	'''
	def __init__(self):
		self.status, self.body, self.headers = None, None, {}

	def SetHttpHeader(self, key, value):
		self.headers[key] = value

	def SendHttpStatus(self, status, body):
		self.status, self.body = status, body

	def AnswerBuffer(self, body, mtype):
		self.status, self.body = 200, body

	def SendMethodNotAllowed(self, allowed):
		self.status = 405


class FakeSession:
	'''	Session stand-in: records commits and rollbacks
	'''
	log = None

	def __enter__(self):
		return self

	def __exit__(self, *args):
		return False

	def commit(self):
		FakeSession.log.append('commit')

	def rollback(self):
		FakeSession.log.append('rollback')


# -------------------------------------------------------------------------------------------------
# Handlers

@pytest.mark.parametrize('view, allowed', [
	(StudyDICOMIndexView, ['POST', 'OPTIONS']), (SeriesDICOMIndexView, ['POST', 'OPTIONS']),
	(StudyDICOMManageView, ['DELETE', 'OPTIONS']), (SeriesDICOMManageView, ['DELETE', 'OPTIONS']),
	(StudyDICOMDownloadView, ['GET', 'OPTIONS']), (SeriesDICOMDownloadView, ['GET', 'OPTIONS']),
])
def test_each_view_answers_only_its_own_verbs(view, allowed):
	assert view()._allowed_methods() == allowed


@pytest.mark.parametrize('base', [DicomResourceBaseView, DicomResourceRedirectView, index_views.IndexBaseView])
def test_base_views_define_no_handlers(base):
	assert not any(hasattr(base, m) for m in ('get', 'head', 'post', 'put', 'patch', 'delete'))


# -------------------------------------------------------------------------------------------------
# Operation log

def statuses(oplog):
	return [(op['Type'], op['ID'], op[gcapicodes.STATUS], op.get(gcapicodes.ERROR)) for op in oplog.operations]


def test_operation_log_records_each_step_with_its_opcode():
	oplog = IndexOperationLog()
	oplog.begin_transaction()
	oplog.begin(CachePatient, PATIENT_ID)
	oplog.begin(CacheStudy, STUDY_ID)
	oplog.commit()

	assert oplog.success
	assert [op[gcapicodes.OPCODE] for op in oplog.operations] == ['index-patient', 'index-study']
	assert statuses(oplog) == [('Patient', PATIENT_ID, 'success', None), ('Study', STUDY_ID, 'success', None)]


def test_failure_marks_the_earlier_steps_of_its_transaction_rolled_back():
	oplog = IndexOperationLog()
	oplog.begin_transaction()
	oplog.begin(CachePatient, PATIENT_ID)
	oplog.begin(CacheStudy, STUDY_ID)
	oplog.begin(CacheSeries, SERIES_IDS[0])
	oplog.fail(RuntimeError('boom'), CacheSeries, SERIES_IDS[0])

	assert not oplog.success
	assert statuses(oplog) == [
		('Patient', PATIENT_ID, 'fail', 'Rolled back: the Series index in the same transaction failed'),
		('Study', STUDY_ID, 'fail', 'Rolled back: the Series index in the same transaction failed'),
		('Series', SERIES_IDS[0], 'fail', 'boom'),
	]


def test_failure_leaves_earlier_transactions_committed():
	oplog = IndexOperationLog()
	oplog.begin_transaction()
	oplog.begin(CachePatient, PATIENT_ID)
	oplog.commit()
	oplog.begin_transaction()
	oplog.begin(CacheSeries, SERIES_IDS[0])
	oplog.fail(RuntimeError('boom'))

	assert statuses(oplog) == [('Patient', PATIENT_ID, 'success', None), ('Series', SERIES_IDS[0], 'fail', 'boom')]


def test_failure_before_any_step_is_recorded_against_the_provided_resource():
	oplog = IndexOperationLog()
	oplog.begin_transaction()
	oplog.fail(RuntimeError('fetch failed'), CacheStudy, STUDY_ID)

	assert statuses(oplog) == [('Study', STUDY_ID, 'fail', 'fetch failed')]


# -------------------------------------------------------------------------------------------------
# Study view: one transaction for patient and study, one per series

@pytest.fixture
def study_view(monkeypatch):
	FakeSession.log = []
	view = StudyDICOMIndexView(sonador_manager=object(), sessionmaker=FakeSession)
	view.uri = '/dicom-web/studies/%s/index' % STUDY_UID
	monkeypatch.setattr(view, 'get_resource', lambda session, *a, **k: type('R', (), { 'publicid': STUDY_ID })())
	return view


def run_post(view):
	output = FakeOutput()
	view.output = output
	view.post(output, view.uri, {})
	return output.status, json.loads(output.body)


def fake_repair_study(manager, session, uid, on_step=None, **kwargs):
	on_step(CachePatient, PATIENT_ID)
	on_step(CacheStudy, uid)
	return type('S', (), { 'series': list(SERIES_IDS) })()


def test_study_view_indexes_every_series_and_answers_200(study_view, monkeypatch):
	monkeypatch.setattr(index_views, 'cache_repair_study', fake_repair_study)
	monkeypatch.setattr(index_views, 'cache_repair_series',
		lambda manager, session, uid, on_step=None, **kwargs: on_step(CacheSeries, uid))

	status, body = run_post(study_view)

	assert status == 200
	assert body[gcapicodes.STATUS] == 'success' and (body['Type'], body['ID']) == ('Study', STUDY_ID)
	assert [(op['Type'], op['ID']) for op in body[gcapicodes.OPERATIONS]] == \
		[('Patient', PATIENT_ID), ('Study', STUDY_ID)] + [('Series', pk) for pk in SERIES_IDS]
	assert FakeSession.log == ['commit'] * 4


def test_study_view_continues_past_a_failing_series(study_view, monkeypatch):
	def repair_series(manager, session, uid, on_step=None, **kwargs):
		on_step(CacheSeries, uid)
		if uid == SERIES_IDS[1]:
			raise RuntimeError('integrity error')

	monkeypatch.setattr(index_views, 'cache_repair_study', fake_repair_study)
	monkeypatch.setattr(index_views, 'cache_repair_series', repair_series)

	status, body = run_post(study_view)

	assert status == 500 and body[gcapicodes.STATUS] == 'fail'
	assert [(op['ID'], op[gcapicodes.STATUS]) for op in body[gcapicodes.OPERATIONS]] == [
		(PATIENT_ID, 'success'), (STUDY_ID, 'success'),
		(SERIES_IDS[0], 'success'), (SERIES_IDS[1], 'fail'), (SERIES_IDS[2], 'success')]
	assert body[gcapicodes.OPERATIONS][3][gcapicodes.ERROR] == 'integrity error'
	assert FakeSession.log == ['commit', 'commit', 'commit']


def test_study_view_attempts_no_series_when_the_study_fails(study_view, monkeypatch):
	def repair_study(manager, session, uid, on_step=None, **kwargs):
		on_step(CachePatient, PATIENT_ID)
		on_step(CacheStudy, uid)
		raise RuntimeError('study failed')

	attempted = []
	monkeypatch.setattr(index_views, 'cache_repair_study', repair_study)
	monkeypatch.setattr(index_views, 'cache_repair_series', lambda *a, **k: attempted.append(a))

	status, body = run_post(study_view)

	assert status == 500 and not attempted and FakeSession.log == []
	assert [(op['Type'], op[gcapicodes.STATUS]) for op in body[gcapicodes.OPERATIONS]] == [('Patient', 'fail'), ('Study', 'fail')]


# -------------------------------------------------------------------------------------------------
# Repair helpers

class Row:
	def __init__(self, uid, orthanc=None, mtime=None):
		self.uid, self.orthanc, self.mtime = uid, orthanc, mtime


class HelperSession:
	'''	Answers the two lookups the repair helpers make: a row's mtime and a private-tag row
	'''
	def __init__(self, existing_mtime=None, privatetags=None):
		self.existing_mtime, self.privatetags, self.flushes = existing_mtime, privatetags, 0

	def query(self, what):
		session = self

		class Query:
			def filter_by(self, **kwargs):
				return self

			def first(self):
				if getattr(what, 'key', None) == 'mtime':
					return None if session.existing_mtime is None else type('M', (), { 'mtime': session.existing_mtime })()
				return session.privatetags

		return Query()

	def flush(self):
		self.flushes += 1


def test_privatetags_replace_configured_values_and_keep_the_rest():
	ci = Row(STUDY_ID, orthanc={ 'StudyDescription': 'kept', 'TagA': 'stale', 'TagB': 'gone' })
	session = HelperSession(privatetags=Row(STUDY_ID, orthanc={ 'TagA': 'current' }))

	maintenance.cache_apply_privatetags(session, CacheStudy, ci, ['TagA', 'TagB'])

	assert ci.orthanc == { 'StudyDescription': 'kept', 'TagA': 'current' }


def test_privatetags_are_left_alone_when_none_are_configured():
	data = { 'TagA': 'unchanged' }
	ci = Row(STUDY_ID, orthanc=data)
	maintenance.cache_apply_privatetags(HelperSession(), CacheStudy, ci, None)
	assert ci.orthanc is data


@pytest.mark.parametrize('preserve, existing, expected', [
	(True, datetime.datetime(2026, 1, 1), datetime.datetime(2026, 1, 1)),
	(True, None, 'index'),
	(False, datetime.datetime(2026, 1, 1), 'index'),
])
def test_repair_level_keeps_an_existing_mtime_only_when_asked(preserve, existing, expected):
	session = HelperSession(existing_mtime=existing)
	steps = []

	ci = maintenance.cache_repair_level(session, CacheSeries, SERIES_IDS[0],
		lambda **kwargs: Row(SERIES_IDS[0], orthanc={}, mtime='index'), preserve_mtime=preserve,
		on_step=lambda model, uid: steps.append((model, uid)))

	assert ci.mtime == expected
	assert steps == [(CacheSeries, SERIES_IDS[0])]
	assert session.flushes == 1


def test_level_tags_select_the_configuration_of_one_level():
	dmeta = lambda resource: type('D', (), { 'resource': resource })()
	tags = { 'Tags': { 'a': dmeta('Study'), 'b': dmeta('Series'), 'c': dmeta('Study') } }

	privatetags, datetags = maintenance.cache_level_tags('Study', { 'Study': ['TagA'] }, tags)

	assert privatetags == ['TagA']
	assert datetags == (tags['Tags']['a'], tags['Tags']['c'])
	assert maintenance.cache_level_tags('Patient', None, None) == (None, ())
