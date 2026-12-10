'''	Azure Blob Storage backend: the Orthanc Team plugin (`AzureBlobStorage` section). Uses
	azure-storage-blob, imported only when this backend is selected.
'''
from .base import StorageProvider, ObjectState, RemoveResult, ListItem, ListPage, \
	STATE_PRESENT, STATE_ABSENT, STATE_UNKNOWN, RETENTION_NONE, RETENTION_VERSIONING, RETENTION_SOFT_DELETE, RETENTION_UNKNOWN


def connection_string_fields(connection_string):
	'''	The parts of an Azure connection string, keys lowercased. Used for the identity, which
		carries the account and endpoint and never the key.
	'''
	fields = {}
	for part in (connection_string or '').split(';'):
		if '=' in part:
			k, v = part.split('=', 1)
			fields[k.strip().lower()] = v.strip()
	return fields


def connection_string_account(connection_string):
	f = connection_string_fields(connection_string)
	endpoint = f.get('blobendpoint')
	if not endpoint and f.get('accountname'):
		endpoint = '%s://%s.blob.%s' % (f.get('defaultendpointsprotocol', 'https'), f['accountname'], f.get('endpointsuffix', 'core.windows.net'))
	return f.get('accountname'), endpoint


class AzureBlobProvider(StorageProvider):
	backend = 'azure'
	batch_remove_limit = 1

	def __init__(self, storage_plugin, naming, container, connection_string=None, request_timeout=30.0, container_client=None,
			service_client=None, **kwargs):
		account, endpoint = connection_string_account(connection_string)
		super().__init__(storage_plugin, naming, container, endpoint=endpoint, account=account, request_timeout=request_timeout, **kwargs)
		if container_client is None:
			from azure.storage.blob import BlobServiceClient
			service_client = BlobServiceClient.from_connection_string(connection_string,
				retry_total=0, connection_timeout=self.phase_timeout(request_timeout), read_timeout=self.phase_timeout(request_timeout))
			container_client = service_client.get_container_client(container)
		self._service = service_client
		self._container = container_client

	def _request_stat(self, name):
		from azure.core.exceptions import ResourceNotFoundError, HttpResponseError
		try:
			p = self._container.get_blob_client(name).get_blob_properties()
			return ObjectState(name, STATE_PRESENT, size=p.size, modified=p.last_modified)
		except ResourceNotFoundError:
			return ObjectState(name, STATE_ABSENT)
		except HttpResponseError as err:
			return ObjectState(name, STATE_UNKNOWN, reason=getattr(err, 'error_code', None) or str(err.status_code))

	def _request_remove(self, names):
		from azure.core.exceptions import ResourceNotFoundError, HttpResponseError
		(name,) = names
		try:
			self._container.delete_blob(name)
			return [RemoveResult(name, True)]
		except ResourceNotFoundError:
			return [RemoveResult(name, True)]
		except HttpResponseError as err:
			return [RemoveResult(name, False, getattr(err, 'error_code', None) or str(err.status_code))]

	def _request_list(self, cursor, limit):
		prefix = self.naming.list_prefix or None
		pages = self._container.list_blobs(name_starts_with=prefix, results_per_page=limit).by_page(continuation_token=cursor)
		page = next(pages)
		items = [ListItem(b.name, b.size, b.last_modified) for b in page]
		return ListPage(items, pages.continuation_token or None)

	def retention(self):
		'''	Soft delete is read from the blob service properties. Versioning is an account setting that
			the data plane does not report; a blob listed with a version identifier shows it. Two
			requests, each with a grant of its own.
		'''
		from .base import GRANT_READ, StoreError
		try:
			soft_delete = self._send(GRANT_READ, self._request_soft_delete)
			if soft_delete is not None:
				return soft_delete
			return self._send(GRANT_READ, self._request_version_sample)
		except StoreError as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': err.reason}
		except Exception as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': type(err).__name__}

	def _request_soft_delete(self):
		from azure.core.exceptions import HttpResponseError
		if self._service is None:
			return None
		try:
			policy = self._service.get_service_properties().get('delete_retention_policy')
		except HttpResponseError as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': getattr(err, 'error_code', None) or str(err.status_code)}
		if policy is not None and policy.enabled:
			return {'Kind': RETENTION_SOFT_DELETE, 'Seconds': (policy.days or 0) * 86400}
		return None

	def _request_version_sample(self):
		from azure.core.exceptions import HttpResponseError
		try:
			sample = next(iter(next(self._container.list_blobs(include=['versions'], results_per_page=1).by_page())), None)
		except HttpResponseError as err:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': getattr(err, 'error_code', None) or str(err.status_code)}
		if sample is None:
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': 'empty-container'}
		if getattr(sample, 'version_id', None):
			return {'Kind': RETENTION_VERSIONING, 'Seconds': None}
		return {'Kind': RETENTION_NONE, 'Seconds': None}
