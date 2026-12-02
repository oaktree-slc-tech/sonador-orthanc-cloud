'''	Storage providers without a store: the naming rules of each supported storage plugin, selection
	from the Orthanc configuration, and the storage identity (oak-tree/medical-imaging/orthanc-sonador#67).

	The names expected here are the ones the storage plugins wrote in the check of V-21
	(oak-tree/medical-imaging/imaging-development-env#107): orthanc-s3, and the Orthanc Team AWS S3
	2.5.4, Azure Blob Storage 2.5.3 and Google Cloud Storage 2.5.3 plugins.
'''
import json

import pytest

from sonador_orthanc.storage import naming, selection, identity
from sonador_orthanc.storage.base import StorageProvider


UUID = 'd88fc4e0-28c3-47a7-9900-b106e16d520a'


# Naming

def test_orthanc_s3_names_are_the_bare_uuid():
	n = naming.BareUuidNaming()
	for atype in (1, 2, 3, 1025):
		assert n.names(UUID, atype) == [UUID]
	assert n.parse(UUID) == naming.ParsedName(UUID, None)


@pytest.mark.parametrize('atype, name', [
	(naming.ATTACHMENT_DICOM, UUID + '.dcm'),
	(naming.ATTACHMENT_DICOM_AS_JSON, UUID + '.json'),
	(naming.ATTACHMENT_DICOM_UNTIL_PIXEL_DATA, UUID + '.dcm.head'),
	(1025, UUID + '.unk'),
])
def test_flat_names_by_attachment_type(atype, name):
	n = naming.OrthancTeamNaming()
	assert n.names(UUID, atype) == [name]
	parsed = n.parse(name)
	assert parsed.uuid == UUID
	assert parsed.attachment_type == (atype if atype in naming.OrthancTeamNaming.EXTENSIONS else None)


@pytest.mark.parametrize('root, name', [
	('orthanc/root', 'orthanc/root/' + UUID + '.dcm'),
	('trail/', 'trail/' + UUID + '.dcm'),
	('', UUID + '.dcm'),
])
def test_flat_names_with_a_root_path(root, name):
	n = naming.OrthancTeamNaming(root=root)
	assert n.names(UUID, 1) == [name]
	assert n.parse(name).uuid == UUID
	# The same file outside the root is not this store's
	if root:
		assert n.parse(UUID + '.dcm').foreign


def test_flat_names_with_encryption():
	n = naming.OrthancTeamNaming(encrypted=True)
	assert n.names(UUID, 1) == [UUID + '.dcm.enc']
	assert n.names(UUID, 1025) == [UUID + '.unk.enc']
	assert n.parse(UUID + '.dcm.enc') == naming.ParsedName(UUID, 1)
	assert n.parse(UUID + '.dcm').foreign


def test_legacy_unknown_files_add_a_second_name_for_headers():
	n = naming.OrthancTeamNaming(legacy_unknown_files=True)
	assert n.names(UUID, 3) == [UUID + '.dcm.head', UUID + '.unk']
	assert n.names(UUID, 1) == [UUID + '.dcm']


def test_legacy_structure():
	n = naming.OrthancTeamNaming(structure='legacy')
	assert n.names(UUID, 1) == ['d8/8f/' + UUID]
	assert n.names(UUID, 1025) == ['d8/8f/' + UUID]
	assert n.parse('d8/8f/' + UUID) == naming.ParsedName(UUID, None)
	# The directories must be the UUID's own first four characters
	assert n.parse('00/00/' + UUID).foreign
	rooted = naming.OrthancTeamNaming(root='r', structure='legacy')
	assert rooted.names(UUID, 1) == ['r/d8/8f/' + UUID]


@pytest.mark.parametrize('name', ['', 'readme.txt', UUID.upper() + '.dcm', UUID + '.dcm.bak', 'x/' + UUID + '.dcm', UUID])
def test_foreign_names(name):
	assert naming.OrthancTeamNaming().parse(name).foreign


def test_unknown_structure_is_refused():
	with pytest.raises(ValueError):
		naming.OrthancTeamNaming(structure='tree')


# Selection

S3 = {'S3': {'aws_access_key_id': 'k', 'aws_secret_access_key': 's', 'aws_region': 'us-east-1', 's3_endpoint': 'http://minio:9000', 's3_bucket': 'images'}}
AWS = {'AwsS3Storage': {'BucketName': 'b', 'Region': 'eu-west-1', 'AccessKey': 'k', 'SecretKey': 's'}}
AZURE = {'AzureBlobStorage': {'ConnectionString': 'DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=secret;EndpointSuffix=core.windows.net', 'ContainerName': 'c'}}
GOOGLE = {'GoogleCloudStorage': {'ServiceAccountFile': '/k.json', 'BucketName': 'g'}}


@pytest.mark.parametrize('conf, section', [(S3, 'S3'), (AWS, 'AwsS3Storage'), (AZURE, 'AzureBlobStorage'), (GOOGLE, 'GoogleCloudStorage')])
def test_each_supported_section_is_selected(conf, section):
	s = selection.select(conf, loaded_plugins=[selection.PLUGIN_IDS[section]])
	assert s.active, s.describe_reason()
	assert s.section == section


def test_no_section_and_several_sections_are_inactive():
	assert selection.select({}).reason == selection.REASON_NO_SECTION
	s = selection.select(dict(S3, **AWS))
	assert s.reason == selection.REASON_SEVERAL_SECTIONS
	assert 'S3' in s.detail and 'AwsS3Storage' in s.detail


def test_legacy_azure_section_is_inactive():
	assert selection.select({'BlobStorage': {'AccountName': 'a'}}).reason == selection.REASON_LEGACY_AZURE_SECTION


def test_plugin_not_loaded_is_inactive():
	assert selection.select(AWS, loaded_plugins=['s3-storage']).reason == selection.REASON_PLUGIN_NOT_LOADED


@pytest.mark.parametrize('extra, reason', [
	({'HybridMode': 'WriteToObjectStorage'}, selection.REASON_HYBRID),
	({'HybridMode': 'WriteToFileSystem'}, selection.REASON_HYBRID),
	({'MigrationFromFileSystemEnabled': True}, selection.REASON_MIGRATION),
	({'StorageStructure': 'tree'}, selection.REASON_STRUCTURE),
	({'NamingScheme': 'new'}, selection.REASON_UNKNOWN_OPTION),
])
def test_options_the_provider_cannot_follow(extra, reason):
	conf = {'AwsS3Storage': dict(AWS['AwsS3Storage'], **extra)}
	assert selection.select(conf).reason == reason


def test_hybrid_mode_disabled_is_accepted():
	conf = {'AwsS3Storage': dict(AWS['AwsS3Storage'], HybridMode='Disabled')}
	assert selection.select(conf).active


def test_unknown_option_of_orthanc_s3_is_inactive():
	conf = {'S3': dict(S3['S3'], prefix='orthanc/')}
	s = selection.select(conf)
	assert s.reason == selection.REASON_UNKNOWN_OPTION and s.detail == 'prefix'


def test_part_b_keys_do_not_change_orthanc_s3_naming():
	conf = {'S3': dict(S3['S3'], deferred_delete=True, deferred_delete_throttle_ms=1000)}
	assert selection.select(conf).active


def test_naming_follows_the_section():
	s = selection.select({'AwsS3Storage': dict(AWS['AwsS3Storage'], RootPath='r', StorageStructure='legacy',
		StorageEncryption={'Enable': True, 'MasterKey': [1, '/k']})})
	n = s.params['naming']
	assert (n.root, n.structure, n.encrypted) == ('r', 'legacy', True)
	assert isinstance(selection.select(S3).params['naming'], naming.BareUuidNaming)


# Identity

class FakeProvider(StorageProvider):
	backend = 's3'


def make(bucket='b', root='', structure='flat', encrypted=False, endpoint='http://minio:9000', plugin='AwsS3Storage'):
	return FakeProvider(plugin, naming.OrthancTeamNaming(root=root, structure=structure, encrypted=encrypted), bucket, endpoint=endpoint)


def test_identity_is_stable_across_instances():
	assert identity.provider_identity(make())[0] == identity.provider_identity(make())[0]


@pytest.mark.parametrize('change', [{'bucket': 'other'}, {'root': 'r'}, {'structure': 'legacy'}, {'encrypted': True},
	{'endpoint': 'http://other:9000'}, {'plugin': 'orthanc-s3'}])
def test_identity_changes_with_what_decides_the_objects(change):
	assert identity.provider_identity(make())[0] != identity.provider_identity(make(**change))[0]


def test_identity_holds_no_credential():
	s = selection.select(AZURE)
	from sonador_orthanc.storage.azure import connection_string_account
	account, endpoint = connection_string_account(s.params['connection_string'])
	p = FakeProvider('AzureBlobStorage', s.params['naming'], 'c', endpoint=endpoint, account=account)
	text = identity.canonical(p.identity_fields())
	assert 'secret' not in text and 'AccountKey' not in text
	assert 'acct' in text and 'https://acct.blob.core.windows.net' in text
	assert set(json.loads(text)) == {'Version', 'Fields'}
