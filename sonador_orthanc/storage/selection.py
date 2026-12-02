'''	Choosing the storage provider from the Orthanc configuration (FR-2 and FR-4 of
	oak-tree/medical-imaging/orthanc-sonador#67).

	Exactly one supported storage section has to be present, and its plugin loaded. The provider is
	inactive, and says why, when there is none or more than one; when the Orthanc Team plugin can
	keep files on local disk (`HybridMode`, `MigrationFromFileSystemEnabled`); when `StorageStructure`
	has a value this release does not know; and when the section holds an option this release does
	not know, since such an option could change object names.
'''
from .naming import BareUuidNaming, OrthancTeamNaming, STRUCTURE_FLAT, STRUCTURE_LEGACY


SECTION_ORTHANC_S3 = 'S3'
SECTION_AWS = 'AwsS3Storage'
SECTION_AZURE = 'AzureBlobStorage'
SECTION_GOOGLE = 'GoogleCloudStorage'
SUPPORTED_SECTIONS = (SECTION_ORTHANC_S3, SECTION_AWS, SECTION_AZURE, SECTION_GOOGLE)

# Plugin identifiers as `GET /plugins` lists them
PLUGIN_IDS = {
	SECTION_ORTHANC_S3: 's3-storage',
	SECTION_AWS: 'AWS S3 Storage',
	SECTION_AZURE: 'Azure Blob Storage',
	SECTION_GOOGLE: 'Google Cloud Storage',
}

STORAGE_PLUGIN_NAMES = {
	SECTION_ORTHANC_S3: 'orthanc-s3',
	SECTION_AWS: 'AwsS3Storage',
	SECTION_AZURE: 'AzureBlobStorage',
	SECTION_GOOGLE: 'GoogleCloudStorage',
}

# Options each storage plugin reads, from its source at the release the images carry. An option
# outside these lists makes the provider inactive.
OPTIONS_ORTHANC_S3 = {
	'aws_access_key_id', 'aws_secret_access_key', 'aws_region', 's3_endpoint', 's3_bucket', 'implementation',
	'transfer_threads', 'connect_timeout', 'request_timeout', 'aws_log_level',
	# queued object removal (oak-tree/medical-imaging/orthanc-s3#5) does not change names
	'deferred_delete', 'deferred_delete_batch_size', 'deferred_delete_throttle_ms', 'deferred_delete_drain',
	'deferred_delete_max_attempts', 'deferred_delete_request_timeout',
}
# Common to the Orthanc Team plugins (`Common/StoragePlugin.cpp`, `Common/BaseStorage.cpp`)
OPTIONS_ORTHANC_TEAM_COMMON = {
	'RootPath', 'StorageStructure', 'EnableLegacyUnknownFiles', 'StorageEncryption', 'HybridMode',
	'MigrationFromFileSystemEnabled', 'StorageDirectory', 'SyncStorageArea',
}
OPTIONS_AWS = OPTIONS_ORTHANC_TEAM_COMMON | {
	'BucketName', 'Region', 'AccessKey', 'SecretKey', 'Endpoint', 'VirtualAddressing', 'ConnectTimeout',
	'ConnectionTimeout', 'RequestTimeout', 'EnableAwsSdkLogs', 'HttpsCACertificates', 'MaxConnections', 'MaxRetries',
	'StorageClass', 'Tags', 'TransferBufferSize', 'TransferPoolSize', 'UseTransferManager',
}
OPTIONS_AZURE = OPTIONS_ORTHANC_TEAM_COMMON | {'ConnectionString', 'ContainerName', 'CreateContainerIfNotExists', 'AccessTier'}
OPTIONS_GOOGLE = OPTIONS_ORTHANC_TEAM_COMMON | {'ServiceAccountFile', 'BucketName', 'MaxRetries', 'TransferStallTimeout'}
OPTIONS = {SECTION_ORTHANC_S3: OPTIONS_ORTHANC_S3, SECTION_AWS: OPTIONS_AWS, SECTION_AZURE: OPTIONS_AZURE, SECTION_GOOGLE: OPTIONS_GOOGLE}

REASON_NO_SECTION = 'no-storage-section'
REASON_SEVERAL_SECTIONS = 'several-storage-sections'
REASON_LEGACY_AZURE_SECTION = 'legacy-blobstorage-section'
REASON_PLUGIN_NOT_LOADED = 'storage-plugin-not-loaded'
REASON_HYBRID = 'hybrid-mode'
REASON_MIGRATION = 'migration-from-filesystem'
REASON_STRUCTURE = 'unknown-storage-structure'
REASON_UNKNOWN_OPTION = 'unknown-option'
REASON_INCOMPLETE = 'incomplete-section'


class Selection:
	'''	The outcome of selection: the section and the parameters a provider is built from, or the
		reason there is none.
	'''
	def __init__(self, section=None, reason=None, detail=None, params=None):
		self.section, self.reason, self.detail, self.params = section, reason, detail, params or {}

	@property
	def active(self):
		return self.reason is None

	@property
	def storage_plugin(self):
		return STORAGE_PLUGIN_NAMES.get(self.section)

	def describe_reason(self):
		return self.reason if not self.detail else '%s: %s' % (self.reason, self.detail)


def _encryption_enabled(section):
	enc = section.get('StorageEncryption')
	return bool(isinstance(enc, dict) and enc.get('Enable', False))


def _team_naming(section):
	structure = section.get('StorageStructure', STRUCTURE_FLAT)
	return OrthancTeamNaming(root=section.get('RootPath', '') or '', structure=structure,
		encrypted=_encryption_enabled(section), legacy_unknown_files=bool(section.get('EnableLegacyUnknownFiles', False)))


def select(orthanc_conf, loaded_plugins=None):
	'''	@param orthanc_conf (dict): the Orthanc configuration (`orthanc.GetConfiguration()`)
		@param loaded_plugins (iterable or None): plugin identifiers from `GET /plugins`; not checked when None
	'''
	present = [s for s in SUPPORTED_SECTIONS if isinstance(orthanc_conf.get(s), dict)]
	if not present:
		if isinstance(orthanc_conf.get('BlobStorage'), dict):
			return Selection(reason=REASON_LEGACY_AZURE_SECTION)
		return Selection(reason=REASON_NO_SECTION)
	if len(present) > 1:
		return Selection(reason=REASON_SEVERAL_SECTIONS, detail=', '.join(present))

	name = present[0]
	section = orthanc_conf[name]
	if loaded_plugins is not None and PLUGIN_IDS[name] not in set(loaded_plugins):
		return Selection(name, REASON_PLUGIN_NOT_LOADED, PLUGIN_IDS[name])

	unknown = sorted(k for k in section if k not in OPTIONS[name])
	if unknown:
		return Selection(name, REASON_UNKNOWN_OPTION, ', '.join(unknown))

	if name == SECTION_ORTHANC_S3:
		if not section.get('s3_bucket'):
			return Selection(name, REASON_INCOMPLETE, 's3_bucket')
		return Selection(name, params={
			'naming': BareUuidNaming(), 'bucket': section['s3_bucket'], 'endpoint': section.get('s3_endpoint') or None,
			'region': section.get('aws_region') or None, 'access_key': section.get('aws_access_key_id') or None,
			'secret_key': section.get('aws_secret_access_key') or None, 'virtual_addressing': False})

	# Orthanc Team plugins
	hybrid = section.get('HybridMode', 'Disabled')
	if hybrid != 'Disabled':
		return Selection(name, REASON_HYBRID, str(hybrid))
	if section.get('MigrationFromFileSystemEnabled', False):
		return Selection(name, REASON_MIGRATION)
	if section.get('StorageStructure', STRUCTURE_FLAT) not in (STRUCTURE_FLAT, STRUCTURE_LEGACY):
		return Selection(name, REASON_STRUCTURE, str(section.get('StorageStructure')))
	naming = _team_naming(section)

	if name == SECTION_AWS:
		if not section.get('BucketName'):
			return Selection(name, REASON_INCOMPLETE, 'BucketName')
		return Selection(name, params={
			'naming': naming, 'bucket': section['BucketName'], 'endpoint': section.get('Endpoint') or None,
			'region': section.get('Region') or None, 'access_key': section.get('AccessKey') or None,
			'secret_key': section.get('SecretKey') or None, 'virtual_addressing': bool(section.get('VirtualAddressing', True))})
	if name == SECTION_AZURE:
		if not section.get('ConnectionString') or not section.get('ContainerName'):
			return Selection(name, REASON_INCOMPLETE, 'ConnectionString, ContainerName')
		return Selection(name, params={'naming': naming, 'container': section['ContainerName'],
			'connection_string': section['ConnectionString']})
	if name == SECTION_GOOGLE:
		if not section.get('BucketName'):
			return Selection(name, REASON_INCOMPLETE, 'BucketName')
		return Selection(name, params={'naming': naming, 'bucket': section['BucketName'],
			'service_account_file': section.get('ServiceAccountFile') or None})


def build_provider(selection, request_timeout=30.0, pacer=None):
	'''	The provider for an active selection. The cloud SDK of that backend is imported here and
		nowhere else (AR-5).
	'''
	if not selection.active:
		return None
	p = dict(selection.params)
	common = {'request_timeout': request_timeout, 'pacer': pacer}
	if selection.section in (SECTION_ORTHANC_S3, SECTION_AWS):
		from .s3 import S3Provider
		return S3Provider(selection.storage_plugin, p.pop('naming'), p.pop('bucket'), **p, **common)
	if selection.section == SECTION_AZURE:
		from .azure import AzureBlobProvider
		return AzureBlobProvider(selection.storage_plugin, p.pop('naming'), p.pop('container'), **p, **common)
	if selection.section == SECTION_GOOGLE:
		from .gcs import GoogleCloudStorageProvider
		return GoogleCloudStorageProvider(selection.storage_plugin, p.pop('naming'), p.pop('bucket'), **p, **common)
