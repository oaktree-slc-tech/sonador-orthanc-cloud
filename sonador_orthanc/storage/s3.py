'''	S3 API backend: oak-tree/medical-imaging/orthanc-s3 (`S3` section) and the Orthanc Team AWS S3
	plugin (`AwsS3Storage` section). Uses boto3, imported only when this backend is selected.
'''
import base64, hashlib

from .base import StorageProvider, StoreError, ObjectState, RemoveResult, ListItem, ListPage, \
	STATE_PRESENT, STATE_ABSENT, STATE_UNKNOWN, RETENTION_NONE, RETENTION_VERSIONING, RETENTION_UNKNOWN


def _content_md5(params, **kwargs):
	'''	`DeleteObjects` requires `Content-MD5` on stores that do not accept the newer checksum headers
		boto3 sends by default (MinIO answers `MissingContentMD5`; check V-21 of
		oak-tree/medical-imaging/imaging-development-env#107).
	'''
	headers = params['headers']
	if 'Content-MD5' not in headers and params.get('body') is not None:
		body = params['body'] if isinstance(params['body'], bytes) else params['body'].encode('utf-8')
		headers['Content-MD5'] = base64.b64encode(hashlib.md5(body).digest()).decode('ascii')


class S3Provider(StorageProvider):
	backend = 's3'
	batch_remove_limit = 1000

	def __init__(self, storage_plugin, naming, bucket, endpoint=None, region=None, access_key=None, secret_key=None,
			virtual_addressing=False, request_timeout=30.0, client=None, **kwargs):
		super().__init__(storage_plugin, naming, bucket, endpoint=endpoint, region=region, request_timeout=request_timeout, **kwargs)
		self._client = client or self._make_client(endpoint, region, access_key, secret_key, virtual_addressing, request_timeout)

	@staticmethod
	def _make_client(endpoint, region, access_key, secret_key, virtual_addressing, timeout):
		import boto3, botocore.config

		config = botocore.config.Config(
			retries={'total_max_attempts': 1},           # one request on the wire per grant
			connect_timeout=StorageProvider.phase_timeout(timeout), read_timeout=StorageProvider.phase_timeout(timeout),
			request_checksum_calculation='when_required',
			s3={'addressing_style': 'virtual' if virtual_addressing else 'path'},
		)
		kwargs = {'region_name': region or None, 'config': config}
		if endpoint:
			kwargs['endpoint_url'] = endpoint
		# Credentials from the section the storage plugin reads, or the SDK's default chain
		if access_key and secret_key:
			kwargs.update(aws_access_key_id=access_key, aws_secret_access_key=secret_key)
		client = boto3.client('s3', **kwargs)
		client.meta.events.register('before-call.s3.DeleteObjects', _content_md5)
		return client

	@staticmethod
	def _code(err):
		r = getattr(err, 'response', None) or {}
		return str((r.get('Error') or {}).get('Code') or ''), (r.get('ResponseMetadata') or {}).get('HTTPStatusCode')

	def _request_stat(self, name):
		from botocore.exceptions import ClientError
		try:
			h = self._client.head_object(Bucket=self.bucket, Key=name)
			return ObjectState(name, STATE_PRESENT, size=h.get('ContentLength'), modified=h.get('LastModified'))
		except ClientError as err:
			code, status = self._code(err)
			# HEAD has no body: 404 is absent; 403 (no ListBucket permission, or refused) is unknown
			if status == 404 or code in ('404', 'NoSuchKey', 'NotFound'):
				return ObjectState(name, STATE_ABSENT)
			return ObjectState(name, STATE_UNKNOWN, reason=code or str(status))

	def _request_remove(self, names):
		r = self._client.delete_objects(Bucket=self.bucket,
			Delete={'Objects': [{'Key': n} for n in names], 'Quiet': False})
		removed = {d.get('Key') for d in r.get('Deleted', [])}
		errors = {e.get('Key'): e.get('Code') or 'error' for e in r.get('Errors', [])}
		out = []
		for n in names:
			if n in errors:
				out.append(RemoveResult(n, False, errors[n]))
			elif n in removed:
				out.append(RemoveResult(n, True))
			else:
				out.append(RemoveResult(n, False, 'no-result'))
		return out

	def _request_list(self, cursor, limit):
		kwargs = {'Bucket': self.bucket, 'MaxKeys': min(limit, 1000)}
		prefix = self.naming.list_prefix
		if prefix:
			kwargs['Prefix'] = prefix
		if cursor:
			kwargs['StartAfter'] = cursor
		r = self._client.list_objects_v2(**kwargs)
		items = [ListItem(o['Key'], o.get('Size'), o.get('LastModified')) for o in r.get('Contents', [])]
		return ListPage(items, items[-1].name if r.get('IsTruncated') and items else None)

	def _request_retention(self):
		from botocore.exceptions import ClientError
		try:
			v = self._client.get_bucket_versioning(Bucket=self.bucket)
		except ClientError as err:
			code, status = self._code(err)
			return {'Kind': RETENTION_UNKNOWN, 'Seconds': None, 'Reason': code or str(status)}
		# A suspended bucket can still hold versions written while versioning was enabled
		if v.get('Status') in ('Enabled', 'Suspended'):
			return {'Kind': RETENTION_VERSIONING, 'Seconds': None, 'Status': v.get('Status')}
		return {'Kind': RETENTION_NONE, 'Seconds': None}
