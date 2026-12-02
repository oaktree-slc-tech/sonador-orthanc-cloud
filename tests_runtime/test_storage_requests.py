'''	Requests of the storage providers (oak-tree/medical-imaging/orthanc-sonador#67; contract S-12):
	when a request is reported, that it has ended by then, and listing in pages with a cursor.

	The transport tests run each SDK against a TCP server in this process, and are skipped for an SDK
	that is not installed (`requirements-storage-cloud.txt`).
'''
import socket, threading, time, types, uuid

import pytest

from sonador_orthanc.storage import naming
from sonador_orthanc.storage.base import StorageProvider, StoreError, STATE_UNKNOWN, REASON_TIMEOUT


# The request wrapper

class Clock:
	def __init__(self):
		self.now = 0.0

	def __call__(self):
		return self.now


def test_a_request_is_reported_only_after_it_has_ended_and_late_is_a_timeout():
	clock = Clock()
	p = StorageProvider('S3', naming.BareUuidNaming(), 'b', request_timeout=10, monotonic=clock)
	ended = []

	def slow():
		clock.now += 12
		ended.append(True)
		return 'answer'

	with pytest.raises(StoreError) as err:
		p._send('read', slow)
	assert ended and err.value.reason == REASON_TIMEOUT

	def fast():
		clock.now += 1
		return 'answer'
	assert p._send('read', fast) == 'answer'


def test_an_sdk_error_after_a_phase_timeout_is_a_timeout():
	clock = Clock()
	p = StorageProvider('S3', naming.BareUuidNaming(), 'b', request_timeout=10, monotonic=clock)

	def read_timeout():
		clock.now += 5
		raise OSError('read timed out')
	with pytest.raises(StoreError) as err:
		p._send('read', read_timeout)
	assert err.value.reason == REASON_TIMEOUT

	def refused():
		raise OSError('connection refused')
	with pytest.raises(OSError):
		p._send('read', refused)


# Google Cloud Storage pages (`start_offset` is inclusive)

class FakeGcsClient:
	'''	Lists names as Google Cloud Storage does: in name order, from `start_offset` inclusive, at most
		`page_size` per page, with a page token when more follow. `max_page` makes every page shorter
		than asked for, and `empty_pages` makes the store answer that many empty pages with a token
		before each page that holds names.
	'''
	def __init__(self, names, max_page=None, empty_pages=0):
		self.names, self.max_page, self.empty_pages, self.requests = sorted(names), max_page, empty_pages, 0

	def bucket(self, name):
		return types.SimpleNamespace(name=name)

	def list_blobs(self, bucket, max_results=None, page_size=None, start_offset=None, prefix=None, page_token=None, **kwargs):
		self.requests += 1
		names = [n for n in self.names if (start_offset is None or n >= start_offset) and (not prefix or n.startswith(prefix))]
		at, empties = (0, 0) if page_token is None else map(int, page_token.split(':'))
		if empties < self.empty_pages and at < len(names):
			return types.SimpleNamespace(pages=iter([[]]), next_page_token='%d:%d' % (at, empties + 1))
		size = min(page_size, self.max_page or page_size)
		page = [types.SimpleNamespace(name=n, size=1, updated=None) for n in names[at:at + size]]
		return types.SimpleNamespace(pages=iter([page]), next_page_token='%d:0' % (at + size) if len(names) > at + size else None)


def gcs(client):
	from sonador_orthanc.storage.gcs import GoogleCloudStorageProvider
	return GoogleCloudStorageProvider('GoogleCloudStorage', naming.OrthancTeamNaming(), 'b', endpoint='http://unused', client=client)


def list_all(p, limit):
	seen, cursor, pages = [], None, 0
	while True:
		page = p.list_page(cursor, limit=limit)
		pages += 1
		seen.extend(i.name for i in page.items)
		if page.cursor is None:
			return seen, pages
		cursor = page.cursor
		assert pages < 100


@pytest.mark.parametrize('limit', [1, 2, 3])
def test_gcs_pages_list_every_name_once_and_end_at_the_end(limit):
	names = ['%02d.dcm' % i for i in range(7)]
	client = FakeGcsClient(names)
	seen, pages = list_all(gcs(client), limit)
	assert seen == names
	assert client.requests == pages


def test_gcs_pages_continue_past_a_cursor_that_was_removed():
	client = FakeGcsClient(['a.dcm', 'b.dcm', 'c.dcm', 'd.dcm'])
	p = gcs(client)
	first = p.list_page(None, limit=1)
	assert [i.name for i in first.items] == ['a.dcm']
	client.names.remove('a.dcm')
	second = p.list_page(first.cursor, limit=1)
	assert [i.name for i in second.items] == ['b.dcm'] and second.cursor == 'b.dcm'


@pytest.mark.parametrize('limit', [1, 2, 3])
@pytest.mark.parametrize('max_page,empty_pages', [(1, 0), (2, 0), (1, 1), (None, 2)])
def test_gcs_short_and_empty_pages_list_every_name_once(limit, max_page, empty_pages):
	names = ['%02d.dcm' % i for i in range(7)]
	client = FakeGcsClient(names, max_page=max_page, empty_pages=empty_pages)
	seen, pages = list_all(gcs(client), limit)
	assert seen == names
	assert client.requests == pages


def test_gcs_page_holding_only_the_cursor_carries_the_page_token():
	client = FakeGcsClient(['a.dcm', 'b.dcm'], max_page=1)
	p = gcs(client)
	page = p.list_page('a.dcm', limit=1)
	assert page.items == [] and page.cursor[0] == 'a.dcm' and page.cursor[1]
	page = p.list_page(page.cursor, limit=1)
	assert [i.name for i in page.items] == ['b.dcm'] and page.cursor is None


# Transport: the request has ended when it is reported

class SilentServer(threading.Thread):
	'''	Accepts connections, reads what is sent, and answers after `delay` seconds (never, when None).
		Records when each connection was closed by the client.
	'''
	def __init__(self, delay=None):
		super().__init__(daemon=True)
		self.delay = delay
		self.sock = socket.socket()
		self.sock.bind(('127.0.0.1', 0))
		self.sock.listen(16)
		self.port = self.sock.getsockname()[1]
		self.opened, self.closed = [], []

	def run(self):
		while True:
			try:
				conn, _ = self.sock.accept()
			except OSError:
				return
			self.opened.append(time.monotonic())
			threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

	def serve(self, conn):
		started = time.monotonic()
		conn.settimeout(0.05)
		answered = False
		while True:
			try:
				data = conn.recv(65536)
				if not data:
					break
			except socket.timeout:
				pass
			except OSError:
				break
			if self.delay is not None and not answered and time.monotonic() - started >= self.delay:
				answered = True
				try:
					conn.sendall(b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n')
				except OSError:
					break
		self.closed.append(time.monotonic())
		conn.close()

	def stop(self):
		self.sock.close()


def provider_for(backend, port, timeout):
	endpoint = 'http://127.0.0.1:%d' % port
	if backend == 's3':
		pytest.importorskip('boto3')
		from sonador_orthanc.storage.s3 import S3Provider
		return S3Provider('AwsS3Storage', naming.BareUuidNaming(), 'b', endpoint=endpoint, region='us-east-1',
			access_key='x', secret_key='y', request_timeout=timeout)
	if backend == 'azure':
		pytest.importorskip('azure.storage.blob')
		from sonador_orthanc.storage.azure import AzureBlobProvider
		return AzureBlobProvider('AzureBlobStorage', naming.OrthancTeamNaming(), 'c', request_timeout=timeout,
			connection_string='DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=a2V5;'
				'BlobEndpoint=%s/devstoreaccount1;' % endpoint)
	pytest.importorskip('google.cloud.storage')
	from sonador_orthanc.storage.gcs import GoogleCloudStorageProvider
	return GoogleCloudStorageProvider('GoogleCloudStorage', naming.OrthancTeamNaming(), 'b', endpoint=endpoint, request_timeout=timeout)


@pytest.mark.parametrize('backend', ['s3', 'azure', 'gcs'])
@pytest.mark.parametrize('delay', [None, 1.6], ids=['never-answers', 'answers-late'])
@pytest.mark.parametrize('call', ['stat', 'remove'])
def test_a_request_to_a_store_that_does_not_answer_has_ended_when_it_is_reported(backend, delay, call):
	timeout = 2.0
	server = SilentServer(delay=delay)
	server.start()
	try:
		p = provider_for(backend, server.port, timeout)
		name = str(uuid.uuid4())
		t0 = time.monotonic()
		if call == 'stat':
			result = p.stat([name])[0]
			assert result.state == STATE_UNKNOWN
		else:
			result = p.remove([name])[0]
			assert not result.removed
		reported = time.monotonic()
		assert reported - t0 <= timeout + 0.5, reported - t0
		assert server.opened
		# Every connection the request opened was closed by the client before the outcome was reported
		deadline = time.monotonic() + 1.0
		while len(server.closed) < len(server.opened) and time.monotonic() < deadline:
			time.sleep(0.02)
		assert len(server.closed) == len(server.opened)
		assert max(server.closed) <= reported + 0.1
		assert max(server.closed) - t0 <= timeout + 0.2
	finally:
		server.stop()
