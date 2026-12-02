'''	Refusal of ingest in each process (oak-tree/medical-imaging/orthanc-sonador#64, items 1 and 2;
	contract S-3).

	Each process keeps in memory the Orthanc identifiers of the resources with an open job, loads
	them before it registers its ingest callback, and reloads them every `BarrierRefreshSeconds`. A
	set not reloaded for `BarrierMaxAgeSeconds` is stale: the process keeps refusing what it names,
	accepts everything else, and reports its refusal as inactive. The callback reads memory only; it
	makes no call into Orthanc and no query.

	C-STORE is refused by the incoming C-STORE filter with status 0xA700. REST upload and STOW-RS are
	not refused here: a received-instance callback that discards an instance answers success to the
	sender. For the first release those uploads are refused by the guard in the database alone; the
	sender sees a database error without the reason, after the index plugin's transaction retries.
'''
import hashlib, json, threading, time, logging

from ..db.deletion import DeletionJob, JOB_CLOSED_STATES

logger = logging.getLogger(__name__)

CSTORE_REFUSAL_STATUS = 0xA700


def orthanc_id(*parts):
	'''	The Orthanc identifier of a resource: SHA-1 of its DICOM identifiers joined by "|", as five
		groups of eight hexadecimal digits (`DicomInstanceHasher`)
	'''
	h = hashlib.sha1('|'.join(parts).encode('utf-8')).hexdigest()
	return '-'.join(h[i:i + 8] for i in range(0, 40, 8))


def instance_resource_ids(patient_id, study_uid, series_uid):
	'''	Orthanc identifiers of the patient, study and series an instance belongs to
	'''
	return (orthanc_id(patient_id), orthanc_id(patient_id, study_uid), orthanc_id(patient_id, study_uid, series_uid))


class ExcludedSet:
	def __init__(self, sessionmaker, refresh_seconds, max_age_seconds, clock=time.monotonic):
		self.sessionmaker = sessionmaker
		self.refresh_seconds = refresh_seconds
		self.max_age_seconds = max_age_seconds
		self.clock = clock
		self._ids = frozenset()
		self._loaded_at = None
		self._lock = threading.Lock()

	def load(self):
		with self.sessionmaker() as session:
			ids = frozenset(r[0] for r in session.query(DeletionJob.resource).filter(DeletionJob.state.notin_(JOB_CLOSED_STATES)))
			session.commit()
		with self._lock:
			self._ids = ids
			self._loaded_at = self.clock()
		return ids

	def add(self, resource_id):
		'''	The accepting process adds its new job at once
		'''
		with self._lock:
			self._ids = self._ids | {resource_id}

	@property
	def loaded(self):
		return self._loaded_at is not None

	@property
	def stale(self):
		with self._lock:
			return self._loaded_at is None or self.clock() - self._loaded_at > self.max_age_seconds

	@property
	def active(self):
		return self.loaded and not self.stale

	def excludes(self, *resource_ids):
		ids = self._ids
		return any(r in ids for r in resource_ids)

	def excludes_instance(self, patient_id, study_uid, series_uid):
		return self.excludes(*instance_resource_ids(patient_id, study_uid, series_uid))


def make_cstore_filter(excluded):
	'''	The incoming C-STORE filter: 0xA700 for an instance under a resource with an open job, 0 otherwise
	'''
	def cstore_filter(received_dicom):
		try:
			tags = json.loads(received_dicom.GetInstanceSimplifiedJson())
		except Exception:
			return 0
		if excluded.excludes_instance(str(tags.get('PatientID', '')), str(tags.get('StudyInstanceUID', '')),
				str(tags.get('SeriesInstanceUID', ''))):
			return CSTORE_REFUSAL_STATUS
		return 0
	return cstore_filter
