'''	Google Cloud Storage backend: the Orthanc Team plugin (`GoogleCloudStorage` section). Uses
	google-cloud-storage, imported only when this backend is selected.

	The storage plugin is built on google-cloud-cpp, which sends its requests to the endpoint in
	`CLOUD_STORAGE_EMULATOR_ENDPOINT` when that variable is set. The provider follows the same
	variable, so that both reach the same store.
'''
import os

from .base import StorageProvider, ObjectState, RemoveResult, ListItem, ListPage, \
	STATE_PRESENT, STATE_ABSENT, STATE_UNKNOWN, RETENTION_NONE, RETENTION_VERSIONING, RETENTION_SOFT_DELETE, RETENTION_UNKNOWN

GCS_DEFAULT_ENDPOINT = 'https://storage.googleapis.com'
GCS_EMULATOR_ENV = 'CLOUD_STORAGE_EMULATOR_ENDPOINT'


def gcs_endpoint(environ=None):
	return (environ if environ is not None else os.environ).get(GCS_EMULATOR_ENV) or GCS_DEFAULT_ENDPOINT


class GoogleCloudStorageProvider(StorageProvider):
	backend = 'gcs'
	batch_remove_limit = 1

	def __init__(self, storage_plugin, naming, bucket, service_account_file=None, endpoint=None, request_timeout=30.0,
			client=None, **kwargs):
		endpoint = endpoint or gcs_endpoint()
		super().__init__(storage_plugin, naming, bucket, endpoint=endpoint, request_timeout=request_timeout, **kwargs)
		if client is None:
			from google.cloud import storage
			options = {'api_endpoint': endpoint}
			if endpoint != GCS_DEFAULT_ENDPOINT:
				from google.auth.credentials import AnonymousCredentials
				client = storage.Client(project=os.environ.get('GOOGLE_CLOUD_PROJECT', 'emulator'),
					credentials=AnonymousCredentials(), client_options=options)
			elif service_account_file:
				client = storage.Client.from_service_account_json(service_account_file, client_options=options)
			else:
				client = storage.Client(client_options=options)
			# Recent releases fetch the bucket's metadata in a background thread on first use, for
			# tracing: a request that takes no grant and is not bounded by the request timeout
			if getattr(client, '_bucket_metadata_cache', None) is not None:
				client._bucket_metadata_cache = None
		self._client = client
		self._bucket = client.bucket(bucket)
		self._timeouts = (self.phase_timeout(request_timeout), self.phase_timeout(request_timeout))   # connect, read

	def _request_stat(self, name):
		from google.api_core.exceptions import NotFound, GoogleAPICallError
		blob = self._bucket.blob(name)
		try:
			# `Blob.reload()` is one GET of the object's metadata
			blob.reload(retry=None, timeout=self._timeouts)
			return ObjectState(name, STATE_PRESENT, size=blob.size, modified=blob.updated)
		except NotFound:
			return ObjectState(name, STATE_ABSENT)
		except GoogleAPICallError as err:
			return ObjectState(name, STATE_UNKNOWN, reason=str(getattr(err, 'code', '') or type(err).__name__))

	def _request_remove(self, names):
		from google.api_core.exceptions import NotFound, GoogleAPICallError
		(name,) = names
		try:
			self._bucket.blob(name).delete(retry=None, timeout=self._timeouts)
			return [RemoveResult(name, True)]
		except NotFound:
			return [RemoveResult(name, True)]
		except GoogleAPICallError as err:
			return [RemoveResult(name, False, str(getattr(err, 'code', '') or type(err).__name__))]

	def _request_list(self, cursor, limit):
		# The cursor is a name, or a name with the page token the store gave after it. `start_offset`
		# is inclusive: after a name, one more is asked for, so that a page holds `limit` names after
		# it whether or not the name itself is still stored. A page can be short or empty while the
		# store has more (it then gives a page token), and the token is carried in the cursor so that
		# the next request continues from it.
		name, token = (tuple(cursor) if isinstance(cursor, (tuple, list)) else (cursor, None))
		size = limit + 1 if name else limit
		kwargs = {'max_results': size, 'page_size': size, 'retry': None, 'timeout': self._timeouts}
		prefix = self.naming.list_prefix
		if prefix:
			kwargs['prefix'] = prefix
		if name:
			kwargs['start_offset'] = name
		if token:
			kwargs['page_token'] = token
		blobs = self._client.list_blobs(self._bucket.name, **kwargs)
		page = next(blobs.pages)
		items = [ListItem(b.name, b.size, b.updated) for b in page if b.name != name]
		token = blobs.next_page_token
		more = bool(token) or len(items) > limit
		items = items[:limit]
		if not more:
			return ListPage(items, None)
		if items:
			return ListPage(items, items[-1].name)
		return ListPage([], (name, token))

	def _request_retention(self):
		from google.api_core.exceptions import GoogleAPICallError
		try:
			self._bucket.reload(retry=None, timeout=self._timeouts)
		except GoogleAPICallError as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': str(getattr(err, 'code', '') or type(err).__name__)}
		soft = getattr(getattr(self._bucket, 'soft_delete_policy', None), 'retention_duration_seconds', None)
		if soft:
			return {'Kind': RETENTION_SOFT_DELETE, 'Seconds': int(soft)}
		if self._bucket.versioning_enabled:
			return {'Kind': RETENTION_VERSIONING, 'Seconds': None}
		return {'Kind': RETENTION_NONE, 'Seconds': None}
