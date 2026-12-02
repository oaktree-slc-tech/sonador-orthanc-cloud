'''	Each storage provider against an emulator of its backend (oak-tree/medical-imaging/orthanc-sonador#67):
	MinIO for the S3 API, Azurite for Azure Blob Storage and fake-gcs-server for Google Cloud Storage.

	The tests need the emulators and the cloud SDKs, and are skipped without them:

	    SONADOR_TEST_S3_ENDPOINT=http://minio:9000 SONADOR_TEST_S3_ACCESS_KEY=... SONADOR_TEST_S3_SECRET_KEY=...
	    SONADOR_TEST_AZURE_CONNECTION_STRING='DefaultEndpointsProtocol=http;AccountName=...;BlobEndpoint=...'
	    SONADOR_TEST_GCS_ENDPOINT=http://gcs:4443
	    SONADOR_TEST_HANG_ENDPOINT=hang:9999      a TCP server that accepts and never answers
	    python3 -m pytest tests_runtime
'''
import os, time, uuid, datetime

import pytest

from sonador_orthanc.storage import naming
from sonador_orthanc.storage.base import STATE_PRESENT, STATE_ABSENT, STATE_UNKNOWN, RETENTION_NONE, RETENTION_VERSIONING, \
	REASON_TIMEOUT


S3_ENDPOINT = os.environ.get('SONADOR_TEST_S3_ENDPOINT')
AZ_CONN = os.environ.get('SONADOR_TEST_AZURE_CONNECTION_STRING')
GCS_ENDPOINT = os.environ.get('SONADOR_TEST_GCS_ENDPOINT')
HANG = os.environ.get('SONADOR_TEST_HANG_ENDPOINT')


def new_uuid():
	return str(uuid.uuid4())


# Each backend: a provider for a fresh bucket, and a way to write an object as a storage plugin would

def s3_backend(naming_rule, versioned=False):
	boto3 = pytest.importorskip('boto3')
	from sonador_orthanc.storage.s3 import S3Provider
	bucket = 'sonador-test-%s' % uuid.uuid4().hex[:12]
	raw = boto3.client('s3', endpoint_url=S3_ENDPOINT, aws_access_key_id=os.environ['SONADOR_TEST_S3_ACCESS_KEY'],
		aws_secret_access_key=os.environ['SONADOR_TEST_S3_SECRET_KEY'], region_name='us-east-1')
	raw.create_bucket(Bucket=bucket)
	if versioned:
		raw.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={'Status': 'Enabled'})
	p = S3Provider('AwsS3Storage', naming_rule, bucket, endpoint=S3_ENDPOINT, region='us-east-1',
		access_key=os.environ['SONADOR_TEST_S3_ACCESS_KEY'], secret_key=os.environ['SONADOR_TEST_S3_SECRET_KEY'], request_timeout=5)
	return p, lambda name, data=b'x': raw.put_object(Bucket=bucket, Key=name, Body=data)


def azure_backend(naming_rule):
	pytest.importorskip('azure.storage.blob')
	from azure.storage.blob import BlobServiceClient
	from sonador_orthanc.storage.azure import AzureBlobProvider
	container = 'sonador-test-%s' % uuid.uuid4().hex[:12]
	BlobServiceClient.from_connection_string(AZ_CONN).create_container(container)
	p = AzureBlobProvider('AzureBlobStorage', naming_rule, container, connection_string=AZ_CONN, request_timeout=5)
	return p, lambda name, data=b'x': p._container.upload_blob(name, data, overwrite=True)


def gcs_backend(naming_rule):
	pytest.importorskip('google.cloud.storage')
	from sonador_orthanc.storage.gcs import GoogleCloudStorageProvider
	bucket = 'sonador-test-%s' % uuid.uuid4().hex[:12]
	p = GoogleCloudStorageProvider('GoogleCloudStorage', naming_rule, bucket, endpoint=GCS_ENDPOINT, request_timeout=5)
	p._client.create_bucket(bucket)
	return p, lambda name, data=b'x': p._bucket.blob(name).upload_from_string(data)


BACKENDS = [
	pytest.param(s3_backend, marks=pytest.mark.skipif(not S3_ENDPOINT, reason='SONADOR_TEST_S3_ENDPOINT is not set'), id='s3'),
	pytest.param(azure_backend, marks=pytest.mark.skipif(not AZ_CONN, reason='SONADOR_TEST_AZURE_CONNECTION_STRING is not set'), id='azure'),
	pytest.param(gcs_backend, marks=pytest.mark.skipif(not GCS_ENDPOINT, reason='SONADOR_TEST_GCS_ENDPOINT is not set'), id='gcs'),
]
NAMINGS = [
	pytest.param(lambda: naming.BareUuidNaming(), id='uuid'),
	pytest.param(lambda: naming.OrthancTeamNaming(), id='flat'),
	pytest.param(lambda: naming.OrthancTeamNaming(root='orthanc/root'), id='flat-root'),
	pytest.param(lambda: naming.OrthancTeamNaming(encrypted=True), id='flat-encrypted'),
	pytest.param(lambda: naming.OrthancTeamNaming(structure='legacy'), id='legacy'),
]


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('make_naming', NAMINGS)
def test_present_absent_and_removal(backend, make_naming):
	p, put = backend(make_naming())
	stored, absent = new_uuid(), new_uuid()
	name = p.names(stored, naming.ATTACHMENT_DICOM)[0]
	put(name, b'dicom')

	states = {s.name: s for s in p.stat([name, p.names(absent, naming.ATTACHMENT_DICOM)[0]])}
	assert states[name].state == STATE_PRESENT and states[name].size == 5
	assert isinstance(states[name].modified, datetime.datetime)
	assert states[p.names(absent, 1)[0]].state == STATE_ABSENT

	# A name the store lists stands for its attachment
	assert p.parse(name).uuid == stored

	results = p.remove([name, p.names(absent, 1)[0]])
	assert all(r.removed for r in results), results         # removing an absent object succeeds
	assert p.stat([name])[0].state == STATE_ABSENT


@pytest.mark.parametrize('limit', [1, 2])
@pytest.mark.parametrize('backend', BACKENDS)
def test_listing_in_name_order_with_a_cursor(backend, limit):
	p, put = backend(naming.OrthancTeamNaming(root='orthanc'))
	uuids = sorted(new_uuid() for _ in range(5))
	for u in uuids:
		put(p.names(u, 1)[0])
	put('foreign/readme.txt')
	put('orthanc/readme.txt')

	seen, cursor = [], None
	while True:
		page = p.list_page(cursor, limit=limit)
		assert len(page.items) <= limit
		seen.extend(i.name for i in page.items)
		if page.cursor is None:
			break
		cursor = page.cursor
	assert seen == sorted(seen) and len(seen) == len(set(seen))
	assert [p.parse(n).uuid for n in seen if not p.parse(n).foreign] == uuids
	assert 'orthanc/readme.txt' in seen and p.parse('orthanc/readme.txt').foreign
	assert 'foreign/readme.txt' not in seen                  # outside the root path


@pytest.mark.parametrize('backend', BACKENDS)
def test_modification_time_of_an_object_written_again(backend):
	p, put = backend(naming.OrthancTeamNaming())
	name = p.names(new_uuid(), 1)[0]
	put(name, b'one')
	first = p.stat([name])[0].modified
	time.sleep(1.2)
	put(name, b'two!')
	second = p.stat([name])[0]
	assert second.size == 4 and second.modified > first


@pytest.mark.skipif(not S3_ENDPOINT, reason='SONADOR_TEST_S3_ENDPOINT is not set')
def test_retention_of_s3_buckets():
	p, _ = s3_backend(naming.BareUuidNaming())
	assert p.retention()['Kind'] == RETENTION_NONE
	v, put = s3_backend(naming.BareUuidNaming(), versioned=True)
	assert v.retention()['Kind'] == RETENTION_VERSIONING

	# On a versioned bucket a removed object is absent: no live object remains (OD-22)
	name = new_uuid()
	put(name)
	assert v.remove([name])[0].removed
	assert v.stat([name])[0].state == STATE_ABSENT


@pytest.mark.skipif(not S3_ENDPOINT, reason='SONADOR_TEST_S3_ENDPOINT is not set')
def test_a_store_that_cannot_be_reached_is_unknown():
	pytest.importorskip('boto3')
	from sonador_orthanc.storage.s3 import S3Provider
	p = S3Provider('AwsS3Storage', naming.BareUuidNaming(), 'b', endpoint='http://127.0.0.1:9', region='us-east-1',
		access_key='x', secret_key='y', request_timeout=2)
	state = p.stat([new_uuid()])[0]
	assert state.state == STATE_UNKNOWN
	assert not p.remove([new_uuid()])[0].removed


@pytest.mark.skipif(not HANG, reason='SONADOR_TEST_HANG_ENDPOINT is not set')
@pytest.mark.parametrize('backend', ['s3', 'azure', 'gcs'])
def test_a_request_that_hangs_ends_by_the_timeout(backend):
	if backend == 's3':
		pytest.importorskip('boto3')
		from sonador_orthanc.storage.s3 import S3Provider
		p = S3Provider('AwsS3Storage', naming.BareUuidNaming(), 'b', endpoint='http://' + HANG, region='us-east-1',
			access_key='x', secret_key='y', request_timeout=2)
	elif backend == 'azure':
		pytest.importorskip('azure.storage.blob')
		from sonador_orthanc.storage.azure import AzureBlobProvider
		p = AzureBlobProvider('AzureBlobStorage', naming.OrthancTeamNaming(), 'c', request_timeout=2,
			connection_string='DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=a2V5;BlobEndpoint=http://%s/devstoreaccount1;' % HANG)
	else:
		pytest.importorskip('google.cloud.storage')
		from sonador_orthanc.storage.gcs import GoogleCloudStorageProvider
		p = GoogleCloudStorageProvider('GoogleCloudStorage', naming.OrthancTeamNaming(), 'b', endpoint='http://' + HANG, request_timeout=2)
	t0 = time.monotonic()
	state = p.stat([new_uuid()])[0]
	elapsed = time.monotonic() - t0
	assert state.state == STATE_UNKNOWN
	assert elapsed < 4.5, elapsed
