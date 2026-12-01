'''	DICOMweb index views: repair the Sonador resource cache for one study or series, addressed
	by its DICOM UID.

		POST {dicomweb_root}/studies/{StudyInstanceUID}/index - patient, study, every child series
		POST {dicomweb_root}/series/{SeriesInstanceUID}/index - patient, study, series

	The internal /cache/{type}/{orthanc-id}/index endpoints index a single row, so these views
	call the repair functions in-process rather than redirect to them.
'''
import logging, json, traceback

import client.apisettings as gcapicodes
from client.errors import ResourceDoesNotExist

from sonador.serialization import SonadorJsonEncoder

from ..db.cache import CacheStudy, CacheSeries
from ..helpers import orthancserver_get_series
from ..cache.web.base import IMAGING_CACHE_RESOURCES
from ..tasks.maintenance import cache_repair_study, cache_repair_series

from .dcmresource import DicomResourceBaseView, DicomStudyObjectMixin, DicomSeriesObjectMixin

logger = logging.getLogger(__name__)


class IndexOperationLog:
	'''	Ordered record of the index operations attempted by one request.

		Each operation is opened by begin() before it runs and closed when the next one begins,
		when its transaction commits, or when it fails. A failure also marks the operations
		that succeeded earlier in the same transaction, which the rollback discarded.
	'''
	def __init__(self):
		self.operations = []
		self._transaction_start = 0
		self._pending = None

	@staticmethod
	def operation(cachemodel, uid):
		return {
			'Type': cachemodel.type, 'ID': uid,
			gcapicodes.OPCODE: IMAGING_CACHE_RESOURCES.get(cachemodel, {}).get(gcapicodes.OPCODE),
		}

	def begin_transaction(self):
		self._transaction_start = len(self.operations)

	def begin(self, cachemodel, uid):
		self._close(gcapicodes.SUCCESS)
		self._pending = self.operation(cachemodel, uid)
		self.operations.append(self._pending)

	def commit(self):
		self._close(gcapicodes.SUCCESS)

	def fail(self, err, cachemodel=None, uid=None):
		'''	Record a failure. When no operation is open (the failure came before the first index
			of the transaction), one is recorded for the provided resource.
		'''
		if self._pending is None:
			self._pending = self.operation(cachemodel, uid)
			self.operations.append(self._pending)

		failed = self._pending
		self._close(gcapicodes.FAIL, error=str(err))

		for op in self.operations[self._transaction_start:]:
			if op is not failed and op.get(gcapicodes.STATUS) == gcapicodes.SUCCESS:
				op[gcapicodes.STATUS] = gcapicodes.FAIL
				op[gcapicodes.ERROR] = 'Rolled back: the %s index in the same transaction failed' % failed.get('Type')

	def _close(self, status, error=None):
		if self._pending is not None:
			self._pending[gcapicodes.STATUS] = status
			if error is not None:
				self._pending[gcapicodes.ERROR] = error
		self._pending = None

	@property
	def success(self):
		return all(op.get(gcapicodes.STATUS) == gcapicodes.SUCCESS for op in self.operations)


class IndexBaseView(DicomResourceBaseView):
	'''	Re-index a study or series and its ancestors in the Sonador resource cache. The request
		is answered after the last commit; the request body is not read.

		@attr dcm_privatetags (dict): configured private tags, keyed by level type
		@attr dcm_datetags (dict): configured date/time tags
	'''
	operation = 'index'
	dcm_privatetags = None
	dcm_datetags = None

	@property
	def tag_kwargs(self):
		return { 'dcm_privatetags': self.dcm_privatetags, 'dcm_datetags': self.dcm_datetags }

	def log_failure(self, err, *args, **kwargs):
		logger.error('Unable to index resource=%s uid=%s. Error:\n%s\n%s' % (
			self.resource_type, self.get_resource_uid(*args, **kwargs), err, traceback.format_exc()))

	def index_response(self, resource_id, oplog):
		'''	Answer the operation log: 200 when every operation succeeded, 500 otherwise
		'''
		return self.send_response(json.dumps({
			'Type': self.resource_type, 'ID': resource_id,
			gcapicodes.OPCODE: IMAGING_CACHE_RESOURCES.get(self.resource_cachemodel, {}).get(gcapicodes.OPCODE),
			gcapicodes.STATUS: gcapicodes.SUCCESS if oplog.success else gcapicodes.FAIL,
			gcapicodes.OPERATIONS: oplog.operations,
		}, cls=SonadorJsonEncoder), status_code=200 if oplog.success else 500)


class StudyDICOMIndexView(DicomStudyObjectMixin, IndexBaseView):
	'''	Re-index the patient and the study in one transaction, then each series of the study
		(as Orthanc reports it) in a transaction of its own. A failing series is recorded and the
		remaining series are still indexed.
	'''
	resource_cachemodel = CacheStudy

	def post(self, output, uri, request, *args, **kwargs):
		oplog = IndexOperationLog()

		try:
			with self.sessionmaker() as session:
				study_id = self.get_resource(session, *args, **kwargs).publicid

		except ResourceDoesNotExist as err:
			return self.resource_not_found(err)

		except Exception as err:
			return self.resource_error(err, *args, **kwargs)

		# Transaction 1: patient and study
		try:
			with self.sessionmaker() as session:
				oplog.begin_transaction()
				s = cache_repair_study(self.sonador_manager, session, study_id, on_step=oplog.begin, **self.tag_kwargs)
				session.commit()
				oplog.commit()
				child_series = list(s.series or [])

		except Exception as err:
			self.log_failure(err, *args, **kwargs)
			oplog.fail(err, CacheStudy, study_id)
			return self.index_response(study_id, oplog)

		# One transaction per series
		for series_uid in child_series:
			try:
				with self.sessionmaker() as session:
					oplog.begin_transaction()
					cache_repair_series(self.sonador_manager, session, series_uid, preserve_mtime=True,
						on_step=oplog.begin, **self.tag_kwargs)
					session.commit()
					oplog.commit()

			except Exception as err:
				logger.error('Unable to index series=%s of study=%s. Error:\n%s\n%s' % (
					series_uid, study_id, err, traceback.format_exc()))
				oplog.fail(err, CacheSeries, series_uid)

		return self.index_response(study_id, oplog)


class SeriesDICOMIndexView(DicomSeriesObjectMixin, IndexBaseView):
	'''	Re-index the patient, the study and the series in one transaction
	'''
	resource_cachemodel = CacheSeries

	def post(self, output, uri, request, *args, **kwargs):
		oplog = IndexOperationLog()

		try:
			with self.sessionmaker() as session:
				r = self.get_resource(session, *args, **kwargs)
				oplog.begin_transaction()

				try:
					sx = orthancserver_get_series(self.sonador_manager, r.publicid)
					cache_repair_study(self.sonador_manager, session, sx.study, preserve_study_mtime=True,
						on_step=oplog.begin, **self.tag_kwargs)
					cache_repair_series(self.sonador_manager, session, r.publicid, on_step=oplog.begin, **self.tag_kwargs)
					session.commit()
					oplog.commit()

				except Exception as err:
					session.rollback()
					self.log_failure(err, *args, **kwargs)
					oplog.fail(err, CacheSeries, r.publicid)

				return self.index_response(r.publicid, oplog)

		except ResourceDoesNotExist as err:
			return self.resource_not_found(err)

		except Exception as err:
			return self.resource_error(err, *args, **kwargs)
