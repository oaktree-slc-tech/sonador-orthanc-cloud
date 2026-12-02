'''	The storage provider interface (contract S-12 of oak-tree/medical-imaging/imaging-development-env#108).

	A provider answers, for the store that Orthanc's storage plugin writes to: the names an
	attachment can have; the state of named objects; removal of named objects; a page of the store
	in name order; what a name stands for; the retention state of the store; and a description of
	itself. Nothing wider.

	Every request a provider sends takes a grant from the deployment's pacing rows first
	(`pacing.py`) and is sent once (the SDK's retries are off). The request runs in the caller's
	thread: its outcome is reported only once it has ended, and no request is left running behind a
	reported timeout.

	The SDK is given a connect timeout and a read timeout of half of `RequestTimeoutSeconds` each
	(decision OD-27). They are not a deadline for the whole request: the connect timeout applies to
	each address that is tried, and the read timeout to each wait for data, so a request can last
	longer than `RequestTimeoutSeconds`. A request that ends after it is reported as a timeout.

	A store that cannot be asked, or that refuses, gives `unknown`, never `absent`.
'''
import time, logging

logger = logging.getLogger(__name__)


STATE_PRESENT = 'present'
STATE_ABSENT = 'absent'
STATE_UNKNOWN = 'unknown'

RETENTION_NONE = 'none'
RETENTION_VERSIONING = 'versioning'
RETENTION_SOFT_DELETE = 'soft-delete'
RETENTION_UNKNOWN = 'unknown'

GRANT_WRITE = 'write'   # removal and listing requests (`ThrottleMs`)
GRANT_READ = 'read'     # existence checks (`ReadThrottleMs`)

REASON_TIMEOUT = 'timeout'
REASON_NOT_SENT = 'grant-expired'

# A grant that is older than one interval when the request is about to leave is not used; a new one is asked for
GRANT_ATTEMPTS = 5


class StoreError(Exception):
	'''	A request the store refused or could not answer. `reason` is short and holds no secret.
	'''
	def __init__(self, reason, detail=None):
		super().__init__(reason)
		self.reason = reason
		self.detail = detail


class ObjectState:
	__slots__ = ('name', 'state', 'size', 'modified', 'reason')

	def __init__(self, name, state, size=None, modified=None, reason=None):
		self.name, self.state, self.size, self.modified, self.reason = name, state, size, modified, reason

	def json(self):
		return {'Name': self.name, 'State': self.state, 'Size': self.size,
			'LastModified': self.modified.isoformat() if self.modified else None, 'Reason': self.reason}

	def __repr__(self):
		return 'ObjectState(%r, %r, reason=%r)' % (self.name, self.state, self.reason)


class RemoveResult:
	'''	Outcome of a removal for one name. Removing an object that is already absent succeeds.
	'''
	__slots__ = ('name', 'removed', 'error')

	def __init__(self, name, removed, error=None):
		self.name, self.removed, self.error = name, removed, error

	def __repr__(self):
		return 'RemoveResult(%r, removed=%r, error=%r)' % (self.name, self.removed, self.error)


class ListItem:
	__slots__ = ('name', 'size', 'modified')

	def __init__(self, name, size, modified):
		self.name, self.size, self.modified = name, size, modified


class ListPage:
	'''	One page of the store in name order. `cursor` is what to pass for the next page, and is
		None on the last one.
	'''
	__slots__ = ('items', 'cursor')

	def __init__(self, items, cursor):
		self.items, self.cursor = items, cursor


class NoPacing:
	'''	Pacing that grants at once. For tests and for tools; a deployment uses `pacing.DatabasePacer`.
	'''
	def acquire(self, kind):
		return time.monotonic()

	def interval(self, kind):
		return 0.0


class StorageProvider:
	'''	Base class of the three backends. Subclasses implement the `_request_*` methods, each of
		which sends exactly one request to the store.
	'''
	backend = None
	batch_remove_limit = 1

	def __init__(self, storage_plugin, naming, bucket, endpoint=None, region=None, account=None,
			request_timeout=30.0, pacer=None, monotonic=time.monotonic):
		self.storage_plugin = storage_plugin
		self.naming = naming
		self.bucket = bucket
		self.endpoint = endpoint
		self.region = region
		self.account = account
		self.request_timeout = float(request_timeout)
		self.pacer = pacer or NoPacing()
		self.monotonic = monotonic

	@staticmethod
	def phase_timeout(request_timeout):
		'''	The connect timeout and the read timeout given to the SDK, each half of the request timeout
		'''
		return float(request_timeout) / 2.0

	# Naming

	def names(self, uuid, attachment_type):
		return self.naming.names(uuid, attachment_type)

	def parse(self, name):
		return self.naming.parse(name)

	# Description and identity fields (FR-10 of oak-tree/medical-imaging/orthanc-sonador#67)

	def identity_fields(self):
		'''	The effective configuration that decides which objects the provider sees. No secret.
		'''
		fields = {'StoragePlugin': self.storage_plugin, 'Backend': self.backend, 'Bucket': self.bucket}
		if self.endpoint:
			fields['Endpoint'] = self.endpoint
		elif self.account:
			fields['Account'] = self.account
		else:
			fields['Region'] = self.region or ''
		fields['Naming'] = self.naming.describe()
		return fields

	def describe(self):
		d = self.naming.describe()
		return {'Provider': self.backend, 'StoragePlugin': self.storage_plugin, 'Bucket': self.bucket,
			'RootPath': d.get('RootPath', ''), 'Naming': d}

	# Sending one request

	def _send(self, kind, fn, *args):
		'''	Take a grant, then send one request in this thread. A grant older than one interval when the
			request is about to leave is not used: the request is not sent, and the caller is told so
			(`grant-expired`). A request that ends after the request timeout, with an answer or an
			error, is reported as a timeout.
		'''
		for _ in range(GRANT_ATTEMPTS):
			granted = self.pacer.acquire(kind)
			interval = self.pacer.interval(kind)
			if not interval or time.monotonic() - granted <= interval:
				break
		else:
			raise StoreError(REASON_NOT_SENT)

		started = self.monotonic()
		try:
			result = fn(*args)
		except Exception:
			if self.monotonic() - started >= self.phase_timeout(self.request_timeout):
				raise StoreError(REASON_TIMEOUT)
			raise
		if self.monotonic() - started > self.request_timeout:
			logger.warning('Storage provider %s: a request ended after RequestTimeoutSeconds (%.1f s); reported as a timeout'
				% (self.backend, self.request_timeout))
			raise StoreError(REASON_TIMEOUT)
		return result

	# The interface

	def stat(self, names):
		'''	The state of each named object, as the store reports it now. One request per name.
		'''
		results = []
		for name in names:
			try:
				results.append(self._send(GRANT_READ, self._request_stat, name))
			except StoreError as err:
				results.append(ObjectState(name, STATE_UNKNOWN, reason=err.reason))
			except Exception as err:
				logger.warning('Storage provider %s: state of "%s" could not be read: %s' % (self.backend, name, type(err).__name__))
				results.append(ObjectState(name, STATE_UNKNOWN, reason=type(err).__name__))
		return results

	def remove(self, names):
		'''	Remove the named objects. Names come from the scope rows of a deletion job or from a
			stored reconciliation report, never from a caller (AR-2). Removing an absent object
			succeeds.
		'''
		results = []
		names = list(names)
		for i in range(0, len(names), self.batch_remove_limit):
			chunk = names[i:i + self.batch_remove_limit]
			try:
				results.extend(self._send(GRANT_WRITE, self._request_remove, chunk))
			except StoreError as err:
				results.extend(RemoveResult(n, False, err.reason) for n in chunk)
			except Exception as err:
				logger.warning('Storage provider %s: removal request failed: %s' % (self.backend, type(err).__name__))
				results.extend(RemoveResult(n, False, type(err).__name__) for n in chunk)
		return results

	def list_page(self, cursor=None, limit=1000):
		'''	One page of the store, in name order, after `cursor`.
		'''
		return self._send(GRANT_WRITE, self._request_list, cursor, int(limit))

	def retention(self):
		'''	Whether the store keeps deleted data: `{'Kind': ..., 'Seconds': ...}` (OD-22).
		'''
		try:
			return self._send(GRANT_READ, self._request_retention)
		except StoreError as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': err.reason}
		except Exception as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': type(err).__name__}

	# Backend requests: each sends exactly one request

	def _request_stat(self, name):
		raise NotImplementedError

	def _request_remove(self, names):
		raise NotImplementedError

	def _request_list(self, cursor, limit):
		raise NotImplementedError

	def _request_retention(self):
		raise NotImplementedError

	def close(self):
		pass
