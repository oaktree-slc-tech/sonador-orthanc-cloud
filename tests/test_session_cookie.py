'''	Unit tests for the browser session of the Orthanc web applications (`web.session`) and for
	reading the session cookie as a credential (`web.secure_user`).

	Run with:  python3 -m pytest tests
'''
import pytest

from sonador_orthanc.apisettings import SONADOR_SESSION_COOKIE
from sonador_orthanc.web import session
from sonador_orthanc.web.secure_user import UserContextMixin

TOKEN = 'h:session-token'
COOKIE = '%s=%s' % (SONADOR_SESSION_COOKIE, TOKEN)


@pytest.mark.parametrize('header, name, expected', [
	('a=1; %s; b=2' % COOKIE, SONADOR_SESSION_COOKIE, TOKEN),
	('%s="%s"' % (SONADOR_SESSION_COOKIE, TOKEN), SONADOR_SESSION_COOKIE, TOKEN),
	(' x = 1 ;y=2=3', 'y', '2=3'),
	('first=1; first=2', 'first', '1'),
	('empty=', 'empty', ''),
	('%s-old=1' % SONADOR_SESSION_COOKIE, SONADOR_SESSION_COOKIE, None),
	('Sonador-Orthanc-Session=1', SONADOR_SESSION_COOKIE, None),
	('noequals; ;', 'noequals', None),
	('', 'a', None),
	(None, 'a', None),
	('a=1', '', None),
])
def test_lookup_cookie(header, name, expected):
	assert session.lookup_cookie(header, name) == expected


@pytest.mark.parametrize('requested, expected', [
	(None, 'ui/app/'),
	('ui/app/', 'ui/app/'),
	('app/explorer.html', 'app/explorer.html'),
	('//attacker.example/', 'ui/app/'),
	('https://attacker.example/', 'ui/app/'),
	('/ui/app/', 'ui/app/'),
	('ui/app/../../x', 'ui/app/'),
])
def test_launch_page_only_allows_known_pages(requested, expected):
	assert session.launch_page(requested) == expected


def test_set_cookie_attributes():
	value = session.set_cookie_header(TOKEN, {}, {})
	assert value.split('; ') == [COOKIE, 'Path=/', 'HttpOnly', 'SameSite=Lax']


def test_set_cookie_secure_follows_forwarded_proto_by_default():
	assert 'Secure' in session.set_cookie_header(TOKEN, {}, {'X-Forwarded-Proto': 'https'}).split('; ')
	assert 'Secure' not in session.set_cookie_header(TOKEN, {}, {'x-forwarded-proto': 'http'}).split('; ')


@pytest.mark.parametrize('setting, proto, secure', [
	(True, 'http', True),
	(False, 'https', False),
	('auto', 'https', True),
])
def test_set_cookie_secure_setting(setting, proto, secure):
	conf = {'SessionCookie': {'Secure': setting}}
	value = session.set_cookie_header(TOKEN, conf, {'x-forwarded-proto': proto})
	assert ('Secure' in value.split('; ')) == secure


def test_set_cookie_max_age():
	assert 'Max-Age=3600' in session.set_cookie_header(TOKEN, {'SessionCookie': {'MaxAge': 3600}}, {})
	for invalid in (0, -1, '3600', True, None):
		assert 'Max-Age' not in session.set_cookie_header(TOKEN, {'SessionCookie': {'MaxAge': invalid}}, {})


def test_clear_cookie():
	value = session.clear_cookie_header({}, {})
	assert value.startswith('%s=;' % SONADOR_SESSION_COOKIE)
	assert 'Max-Age=0' in value.split('; ')


HOST = {'host': 'orthanc.example:8842'}
HTTPS = dict(HOST, **{'x-forwarded-proto': 'https'})


@pytest.mark.parametrize('method', ['GET', 'HEAD', 'OPTIONS'])
def test_safe_methods_pass(method):
	assert session.csrf_refusal(method, dict(HOST, cookie=COOKIE, origin='https://attacker.example')) is None


def test_request_without_the_cookie_passes():
	assert session.csrf_refusal('POST', dict(HOST, origin='https://attacker.example')) is None


def test_same_origin_post_passes():
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, origin='http://orthanc.example:8842')) is None
	assert session.csrf_refusal('POST', dict(HTTPS, cookie=COOKIE, origin='https://orthanc.example:8842')) is None


@pytest.mark.parametrize('method', ['POST', 'PUT', 'DELETE'])
def test_cross_origin_cookie_request_is_refused(method):
	assert session.csrf_refusal(method, dict(HOST, cookie=COOKIE, origin='http://other.example:8842'))
	assert session.csrf_refusal(method, dict(HOST, cookie=COOKIE, origin='http://orthanc.example:9999'))


def test_cookie_request_without_origin_or_referer_is_refused():
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE))
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, origin='null'))


def test_referer_is_used_without_origin():
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, referer='http://orthanc.example:8842/ui/app/')) is None
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, referer='http://other.example/page'))


def test_forwarded_host_is_the_addressed_host():
	assert session.csrf_refusal('POST', {'host': 'orthanc', 'x-forwarded-host': 'orthanc.example:8842',
		'cookie': COOKIE, 'origin': 'http://orthanc.example:8842'}) is None
	# Behind a proxy that sends X-Forwarded-Host, the internal Host header does not count
	assert session.csrf_refusal('POST', {'host': 'orthanc.example:8842', 'x-forwarded-host': 'public.example',
		'cookie': COOKIE, 'origin': 'http://orthanc.example:8842'})


@pytest.mark.parametrize('origin', ['http://orthanc.example:8842', 'http://orthanc.example:8070'])
def test_a_host_without_its_port_does_not_match_another_port(origin):
	'''	A proxy that drops the port: the host stands for the scheme's default port, not for any port
	'''
	assert session.csrf_refusal('POST', {'host': 'orthanc.example', 'cookie': COOKIE, 'origin': origin})


@pytest.mark.parametrize('origin, host, proto', [
	('http://orthanc.example', 'orthanc.example', None),
	('http://orthanc.example', 'orthanc.example:80', None),
	('http://orthanc.example:80', 'orthanc.example', None),
	('https://orthanc.example', 'orthanc.example', 'https'),
	('https://orthanc.example', 'orthanc.example:443', 'https'),
	('https://orthanc.example:443', 'orthanc.example', 'HTTPS'),
	('HTTP://ORTHANC.example:8842', 'orthanc.EXAMPLE:8842', None),
])
def test_default_ports_and_case(origin, host, proto):
	headers = {'host': host, 'cookie': COOKIE, 'origin': origin}
	if proto:
		headers['x-forwarded-proto'] = proto
	assert session.csrf_refusal('POST', headers) is None


@pytest.mark.parametrize('origin, host', [
	('https://orthanc.example', 'orthanc.example:80'),
	('http://orthanc.example', 'orthanc.example:443'),
	('http://orthanc.example.attacker.test', 'orthanc.example'),
	('http://orthanc.example:8842', 'orthanc.example:88420'),
	('not a url', 'orthanc.example'),
	('http://orthanc.example', 'orthanc.example:notaport'),
	('http://user@orthanc.example', 'orthanc.example'),
])
def test_mismatched_or_malformed_origins_are_refused(origin, host):
	assert session.csrf_refusal('POST', {'host': host, 'cookie': COOKIE, 'origin': origin})


@pytest.mark.parametrize('origin, proto, direct', [
	# The server's scheme comes from the proxy or from Orthanc, never from the submitted origin
	('https://orthanc.example:8842', None, 'http'),
	('http://orthanc.example:8842', 'https', 'http'),
	('http://orthanc.example:8842', None, 'https'),
	('https://orthanc.example:8842', 'http', 'https'),
])
def test_a_scheme_other_than_the_servers_is_refused(origin, proto, direct):
	headers = dict(HOST, cookie=COOKIE, origin=origin)
	if proto:
		headers['x-forwarded-proto'] = proto
	assert session.csrf_refusal('POST', headers, direct_scheme=direct)


def test_orthanc_serving_https_itself_sets_the_scheme():
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, origin='https://orthanc.example:8842'),
		direct_scheme='https') is None


@pytest.mark.parametrize('origin, proto', [
	('ftp://orthanc.example:8842', None),
	('ws://orthanc.example:8842', None),
	('file://orthanc.example:8842', None),
	('http://orthanc.example:8842', 'ftp'),
	('ftp://orthanc.example:8842', 'ftp'),
])
def test_unsupported_schemes_are_refused(origin, proto):
	headers = dict(HOST, cookie=COOKIE, origin=origin)
	if proto:
		headers['x-forwarded-proto'] = proto
	assert session.csrf_refusal('POST', headers)


@pytest.mark.parametrize('extra', [
	{'x-forwarded-host': 'orthanc.example:8842, other.example:8842'},
	{'x-forwarded-host': 'other.example:8842,orthanc.example:8842'},
	{'x-forwarded-proto': 'http, https'},
	{'x-forwarded-proto': 'http,http'},
	{'host': 'orthanc.example:8842,orthanc.example:8842'},
	{'host': ''},
])
def test_ambiguous_or_missing_forwarded_information_is_refused(extra):
	headers = dict(HOST, cookie=COOKIE, origin='http://orthanc.example:8842')
	headers.update(extra)
	assert session.csrf_refusal('POST', headers)


ORIGINS = {'SessionCookie': {'Origins': ['https://orthanc.example', 'https://imaging.example:8443']}}


@pytest.mark.parametrize('origin', ['https://orthanc.example', 'https://orthanc.example:443',
	'https://imaging.example:8443'])
def test_configured_origins_are_admitted(origin):
	# The configured origins decide; the request's headers do not
	headers = {'host': 'internal:8042', 'x-forwarded-host': 'a, b', 'cookie': COOKIE, 'origin': origin}
	assert session.csrf_refusal('POST', headers, ORIGINS) is None


@pytest.mark.parametrize('origin', ['http://orthanc.example', 'https://imaging.example',
	'https://internal:8042', 'https://orthanc.example:8443'])
def test_other_origins_are_refused_when_origins_are_configured(origin):
	headers = {'host': 'internal:8042', 'cookie': COOKIE, 'origin': origin}
	if origin == 'https://internal:8042':
		headers['x-forwarded-proto'] = 'https'
	assert session.csrf_refusal('POST', headers, ORIGINS)


def test_a_single_configured_origin_may_be_a_string():
	conf = {'SessionCookie': {'Origins': 'https://orthanc.example:8842'}}
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, origin='https://orthanc.example:8842'), conf) is None
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, origin='http://orthanc.example:8842'), conf)


@pytest.mark.parametrize('setting', [[], ['ftp://orthanc.example'], ['orthanc.example:8842'], 42, [None]])
def test_invalid_configured_origins_admit_nothing(setting):
	conf = {'SessionCookie': {'Origins': setting}}
	assert session.csrf_refusal('POST', dict(HOST, cookie=COOKIE, origin='http://orthanc.example:8842'), conf)


def test_request_filter_passes_the_configuration():
	request_filter = session.session_request_filter(ORIGINS, 'http')
	assert request_filter('/tools/find', method='POST', headers={'host': 'internal', 'cookie': COOKIE,
		'origin': 'https://orthanc.example'})
	assert not request_filter('/tools/find', method='POST', headers={'host': 'internal', 'cookie': COOKIE,
		'origin': 'http://internal'})


@pytest.mark.parametrize('header', ['Authorization', 'token'])
def test_credential_header_exempts_the_request(header):
	headers = dict(HOST, cookie=COOKIE, origin='http://other.example')
	headers[header] = 'Bearer x'
	assert session.csrf_refusal('POST', headers) is None


def test_get_user_creds_reads_the_cookie():
	creds = UserContextMixin().get_user_creds({'headers': {'cookie': 'a=1; ' + COOKIE}, 'get': {}})
	assert creds[1] == TOKEN


def test_get_user_creds_order():
	reader = UserContextMixin()
	assert reader.get_user_creds({'headers': {'authorization': 'Bearer abc', 'cookie': COOKIE}}) == ['Bearer', 'abc']
	assert reader.get_user_creds({'headers': {'cookie': COOKIE}, 'get': {'token': 'h:query'}})[1] == 'h:query'
	assert reader.get_user_creds({'headers': {'token': 'h:header', 'cookie': COOKIE}})[1] == 'h:header'


def test_get_user_creds_reads_the_token_header_when_the_query_has_other_arguments():
	creds = UserContextMixin().get_user_creds({'headers': {'token': 'h:header'}, 'get': {'limit': '10'}})
	assert creds[1] == 'h:header'


# --- The launch and logout routes as `init_session_endpoints` registers them --------------------

class RecordingOutput:
	'''	Records what a view writes to the Orthanc SDK output
	'''
	def __init__(self):
		self.headers, self.status, self.body = {}, None, None

	def SetHttpHeader(self, key, value):
		self.headers[key] = value

	def SendHttpStatus(self, status, body=None):
		self.status, self.body = status, body

	def AnswerBuffer(self, body, mtype):
		self.status, self.body = 200, body


class ViewAdapter:
	'''	The contract of `sonador_orthanc_common.web.OrthancBaseView` that the session views rely on
		(that package is stubbed in this suite): `as_view` accepts only existing class attributes and
		sets them on the instance; the callback is `view(output, uri, **request)`; `request_headers`
		is the request's headers; `send_response` writes headers, then the status.
	'''
	http_method_names = ('get', 'post')

	def __init__(self, **kwargs):
		for key, value in kwargs.items():
			setattr(self, key, value)

	@classmethod
	def as_view(cls, **initkwargs):
		for key in initkwargs:
			if not hasattr(cls, key):
				raise TypeError('%s() received an invalid keyword %r' % (cls.__name__, key))

		def view(output, uri, **request):
			self = cls(**initkwargs)
			self.output, self.request = output, request
			self.request_headers = request.get('headers', {})
			return getattr(self, request.get('method', '').lower())(output, uri, request)
		return view

	def send_response(self, response, status_code=None, headers=None, mtype='application/json'):
		for key, value in (headers or {}).items():
			self.output.SetHttpHeader(key, value)
		self.output.SendHttpStatus(status_code, response)


@pytest.fixture
def registered(monkeypatch):
	'''	Runs `init_session_endpoints` against a recording Orthanc SDK and returns a function
		`(orthanc_config, sonador_conf) -> {uri: callback}`
	'''
	import json, orthanc
	from sonador_orthanc.web import base

	monkeypatch.setattr(base, 'OrthancBaseView', ViewAdapter, raising=False)
	monkeypatch.setattr(UserContextMixin, 'init_user_context', lambda self, request, *a, **kw: None)

	def register(orthanc_config, sonador_conf=None):
		callbacks = {}
		monkeypatch.setattr(orthanc, 'GetConfiguration', lambda: json.dumps(orthanc_config), raising=False)
		monkeypatch.setattr(orthanc, 'RegisterRestCallback',
			lambda uri, callback: callbacks.__setitem__(uri, callback), raising=False)
		monkeypatch.setattr(orthanc, 'RegisterIncomingHttpRequestFilter',
			lambda callback: callbacks.__setitem__('filter', callback), raising=False)
		session.init_session_endpoints(object(), sonador_conf or {})
		return callbacks
	return register


def _cookie_attributes(callbacks, uri, method, headers):
	output = RecordingOutput()
	request = {'method': method, 'headers': headers}
	if uri == session.LAUNCH_URL:
		request['get'] = {'token': TOKEN, 'next': 'ui/app/'}
	callbacks[uri](output, uri, **request)
	return output.status, output.headers['Set-Cookie'].split('; ')


@pytest.mark.parametrize('orthanc_config, headers, secure', [
	({}, {'host': 'orthanc.example'}, False),
	({'SslEnabled': False}, {'host': 'orthanc.example'}, False),
	({'SslEnabled': True}, {'host': 'orthanc.example'}, True),
	({}, {'host': 'orthanc', 'x-forwarded-proto': 'https'}, True),
	({'SslEnabled': True}, {'host': 'orthanc', 'x-forwarded-proto': 'http'}, False),
], ids=['direct-http', 'direct-http-explicit', 'direct-https', 'proxy-terminates-tls', 'proxy-http-to-https'])
def test_registered_routes_mark_the_cookie_secure_for_the_browser_scheme(registered, orthanc_config, headers, secure):
	'''	The launch and the logout set and clear the cookie with the same Secure attribute: the
		proxy's X-Forwarded-Proto when it sends one, otherwise the scheme Orthanc serves itself
	'''
	callbacks = registered(orthanc_config)

	status, attributes = _cookie_attributes(callbacks, session.LAUNCH_URL, 'GET', headers)
	assert status == 302
	assert '%s=%s' % (SONADOR_SESSION_COOKIE, TOKEN) in attributes
	assert ('Secure' in attributes) is secure

	status, attributes = _cookie_attributes(callbacks, session.LOGOUT_URL, 'POST', headers)
	assert status == 204
	assert 'Max-Age=0' in attributes
	assert ('Secure' in attributes) is secure


@pytest.mark.parametrize('setting, orthanc_config, headers, secure', [
	(False, {'SslEnabled': True}, {'host': 'orthanc.example'}, False),
	(False, {}, {'host': 'orthanc', 'x-forwarded-proto': 'https'}, False),
	(True, {}, {'host': 'orthanc.example'}, True),
])
def test_registered_routes_keep_the_explicit_secure_setting(registered, setting, orthanc_config, headers, secure):
	callbacks = registered(orthanc_config, {'SessionCookie': {'Secure': setting}})
	for uri, method in ((session.LAUNCH_URL, 'GET'), (session.LOGOUT_URL, 'POST')):
		_, attributes = _cookie_attributes(callbacks, uri, method, headers)
		assert ('Secure' in attributes) is secure


def test_registered_filter_uses_the_same_direct_scheme(registered):
	'''	With native TLS, the filter admits the server's https origin and refuses its http one
	'''
	callbacks = registered({'SslEnabled': True})
	headers = {'host': 'orthanc.example', 'cookie': COOKIE}
	assert callbacks['filter']('/tools/find', method='POST', headers=dict(headers, origin='https://orthanc.example'))
	assert not callbacks['filter']('/tools/find', method='POST', headers=dict(headers, origin='http://orthanc.example'))


@pytest.mark.parametrize('ssl, proto, secure', [
	(False, None, False), (True, None, True), (False, 'https', True), (True, 'http', False),
])
def test_cookie_helpers_use_the_direct_scheme_without_a_forwarded_one(ssl, proto, secure):
	headers = {'x-forwarded-proto': proto} if proto else {}
	direct = 'https' if ssl else 'http'
	assert ('Secure' in session.set_cookie_header(TOKEN, {}, headers, direct).split('; ')) is secure
	assert ('Secure' in session.clear_cookie_header({}, headers, direct).split('; ')) is secure
