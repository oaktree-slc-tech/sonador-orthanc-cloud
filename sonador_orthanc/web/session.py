'''	Browser session for the Orthanc web applications (Orthanc Explorer 2, the legacy explorer).

	Sonador opens an application through `/sonador/launch?token=<session token>&next=<page>`. The
	launch route stores the token in an HttpOnly cookie and redirects to the page. Every later
	request from the browser carries the cookie: the applications' own API calls, preview images,
	links opened in a new tab and reloads. The authorization plugin reads it through its
	`TokenCookies` option and forwards it to Sonador under the cookie's name.

	Because a cookie is sent by the browser on its own, a state-changing request authenticated only
	by the cookie must come from the server's own origin (`csrf_refusal`).
'''
import logging
from urllib.parse import urlsplit

from ..apisettings import SONADOR_SESSION_COOKIE, SONADOR_CONF_SESSION_COOKIE, \
	SONADOR_CONF_SESSION_COOKIE_SECURE, SONADOR_CONF_SESSION_COOKIE_MAX_AGE, SONADOR_CONF_SESSION_COOKIE_ORIGINS

logger = logging.getLogger(__name__)

LAUNCH_URL = '/sonador/launch'
LOGOUT_URL = '/sonador/logout'

# Pages the launch route redirects to, relative to the server root
LAUNCH_PAGES = ('ui/app/', 'app/explorer.html')
LAUNCH_PAGE_DEFAULT = 'ui/app/'

SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')

# Credential headers. A page on another origin can add them only if the server's CORS policy
# allows it, so the filter assumes such a request was not forged by a cross-site page. It does not
# check the credential: the authorization plugin and the views do. Query-string credentials do not
# exempt a request: a plain cross-site form can add them.
CREDENTIAL_HEADERS = ('authorization', 'token')


def lookup_cookie(cookie_header, name):
	'''	Value of the cookie `name` in a `Cookie` request header, or None. Names are case-sensitive and
		the first match wins.
	'''
	if not cookie_header or not name:
		return None

	for pair in cookie_header.split(';'):
		key, sep, value = pair.partition('=')
		if sep and key.strip() == name:
			value = value.strip()
			if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
				value = value[1:-1]
			return value

	return None


def launch_page(requested):
	'''	Relative URL of the page the launch route redirects to: one of `LAUNCH_PAGES`, the default
		when nothing or anything else is requested.
	'''
	return requested if requested in LAUNCH_PAGES else LAUNCH_PAGE_DEFAULT


def _header(headers, name):
	for key, value in (headers or {}).items():
		if key.lower() == name:
			return value
	return None


def cookie_is_secure(conf, headers, direct_scheme='http'):
	'''	Whether the cookie is marked Secure. `SessionCookie.Secure` set to true or false decides;
		otherwise ("auto", the default) the cookie is Secure when the browser's request used HTTPS:
		the proxy's `X-Forwarded-Proto`, or without it the scheme Orthanc itself serves
		(`direct_scheme`).
	'''
	setting = (conf or {}).get(SONADOR_CONF_SESSION_COOKIE, {}).get(SONADOR_CONF_SESSION_COOKIE_SECURE, 'auto')
	if isinstance(setting, bool):
		return setting

	proto = (_header(headers, 'x-forwarded-proto') or '').split(',')[0].strip().lower()
	return (proto or direct_scheme) == 'https'


def set_cookie_header(token, conf, headers, direct_scheme='http'):
	'''	`Set-Cookie` value that stores the session token
	'''
	parts = ['%s=%s' % (SONADOR_SESSION_COOKIE, token), 'Path=/', 'HttpOnly', 'SameSite=Lax']

	max_age = (conf or {}).get(SONADOR_CONF_SESSION_COOKIE, {}).get(SONADOR_CONF_SESSION_COOKIE_MAX_AGE)
	if isinstance(max_age, int) and not isinstance(max_age, bool) and max_age > 0:
		parts.append('Max-Age=%d' % max_age)

	if cookie_is_secure(conf, headers, direct_scheme):
		parts.append('Secure')

	return '; '.join(parts)


def clear_cookie_header(conf, headers, direct_scheme='http'):
	'''	`Set-Cookie` value that removes the session cookie
	'''
	parts = ['%s=' % SONADOR_SESSION_COOKIE, 'Path=/', 'HttpOnly', 'SameSite=Lax', 'Max-Age=0']
	if cookie_is_secure(conf, headers, direct_scheme):
		parts.append('Secure')
	return '; '.join(parts)


DEFAULT_PORTS = {'http': 80, 'https': 443}


def _single(value):
	'''	The header value stripped, None when absent or empty, and False when it lists several values
	'''
	value = (value or '').strip()
	if not value:
		return None
	return False if ',' in value else value


def _origin(scheme, netloc):
	'''	(scheme, host, port) of an http or https origin, the port defaulting to the scheme's; None when
		the scheme is another or the host is malformed
	'''
	scheme = (scheme or '').strip().lower()
	if scheme not in DEFAULT_PORTS or not netloc:
		return None
	try:
		parts = urlsplit('//' + netloc.strip().lower())
		port = parts.port
	except ValueError:
		return None
	if not parts.hostname or parts.username is not None or parts.password is not None or parts.path:
		return None
	return scheme, parts.hostname, port if port is not None else DEFAULT_PORTS[scheme]


def _url_origin(url):
	try:
		parts = urlsplit((url or '').strip())
	except ValueError:
		return None
	return _origin(parts.scheme, parts.netloc)


def configured_origins(conf):
	'''	Origins set in `SessionCookie.Origins` (a URL or a list of them), as (scheme, host, port); None
		when the setting is absent. An invalid entry is left out, so a setting with none valid admits no
		origin.
	'''
	setting = (conf or {}).get(SONADOR_CONF_SESSION_COOKIE, {}).get(SONADOR_CONF_SESSION_COOKIE_ORIGINS)
	if setting is None:
		return None
	if isinstance(setting, str):
		setting = [setting]
	if not isinstance(setting, list):
		logger.warning('SessionCookie.Origins must be a URL or a list of URLs')
		return set()

	origins = set()
	for entry in setting:
		origin = _url_origin(entry) if isinstance(entry, str) else None
		if origin is None:
			logger.warning('SessionCookie.Origins: %r is not an http or https origin' % (entry,))
		else:
			origins.add(origin)
	return origins


def request_origin(headers, direct_scheme='http'):
	'''	(scheme, host, port) the request was addressed to, or None when the headers do not establish it.

		The scheme is the proxy's `X-Forwarded-Proto`, otherwise the scheme Orthanc itself serves
		(`direct_scheme`). The host and port are the proxy's `X-Forwarded-Host`, otherwise `Host`, a
		missing port standing for the scheme's default. A header that lists several values, or a scheme
		other than http and https, establishes nothing.
	'''
	proto = _single(_header(headers, 'x-forwarded-proto'))
	host = _single(_header(headers, 'x-forwarded-host'))
	if host is None:
		host = _single(_header(headers, 'host'))
	if proto is False or not host:
		return None
	return _origin(proto or direct_scheme, host)


def server_origins(conf, headers, direct_scheme='http'):
	'''	Origins a state-changing request authenticated by the session cookie may come from: the configured
		`SessionCookie.Origins` when set, otherwise the origin the request was addressed to
	'''
	origins = configured_origins(conf)
	if origins is not None:
		return origins
	origin = request_origin(headers, direct_scheme)
	return {origin} if origin else set()


def csrf_refusal(method, headers, conf=None, direct_scheme='http'):
	'''	Reason to refuse a request, or None to let it through.

		A request whose only credential is the session cookie and whose method changes state must name
		this server as its origin, in `Origin` or, without one, in `Referer`: the same scheme, host and
		port (`server_origins`).
	'''
	if (method or '').upper() in SAFE_METHODS:
		return None

	if lookup_cookie(_header(headers, 'cookie'), SONADOR_SESSION_COOKIE) is None:
		return None

	if any(_header(headers, name) for name in CREDENTIAL_HEADERS):
		return None

	source = _header(headers, 'origin')
	if not source or source == 'null':
		source = _header(headers, 'referer')
	if not source:
		return 'no Origin or Referer on a request authenticated by the session cookie'

	allowed = server_origins(conf, headers, direct_scheme)
	if not allowed:
		return 'the server origin is not established (SessionCookie.Origins or the forwarded headers)'
	if _url_origin(source) not in allowed:
		return 'cross-origin request authenticated by the session cookie'

	return None


def _launch_views():
	'''	The views import the Sonador client and the Orthanc SDK, which the helpers above do not need
	'''
	from client.errors import ClientOperationError, ConfigurationError
	from .base import OrthancBaseView
	from .secure_user import UserContextMixin

	class SessionLaunchView(UserContextMixin, OrthancBaseView):
		'''	`GET /sonador/launch?token=<session token>&next=<page>`: checks the token with Sonador, stores
			it in the session cookie and redirects to the page.
		'''
		http_method_names = ('get',)
		sonador_manager = None
		conf = None
		direct_scheme = 'http'

		def get(self, output, uri, request, *args, **kwargs):
			token = (request.get('get') or {}).get('token')
			if not token:
				return self.send_response('{"Message": "A launch needs a token"}', status_code=400)

			try:
				self.init_user_context({'get': {'token': token}})
			except (ClientOperationError, ConfigurationError, ValueError) as err:
				logger.warning('Session launch refused: the token was not accepted by Sonador (%s)' % err)
				return self.send_response('{"Message": "The launch token could not be verified"}', status_code=403)

			page = launch_page((request.get('get') or {}).get('next'))
			return self.send_response('', status_code=302, mtype='text/plain', headers={
				'Location': '../' + page,
				'Set-Cookie': set_cookie_header(token, self.conf, self.request_headers, self.direct_scheme),
				'Cache-Control': 'no-store',
				'Referrer-Policy': 'no-referrer',
			})

	class SessionLogoutView(OrthancBaseView):
		'''	`POST /sonador/logout`: removes the session cookie
		'''
		http_method_names = ('post',)
		conf = None
		direct_scheme = 'http'

		def post(self, output, uri, request, *args, **kwargs):
			return self.send_response('', status_code=204, mtype='text/plain', headers={
				'Set-Cookie': clear_cookie_header(self.conf, self.request_headers, self.direct_scheme),
				'Cache-Control': 'no-store',
			})

	return SessionLaunchView, SessionLogoutView


def _http_method_name(method):
	'''	The incoming-request filter receives the method as an `orthanc.HttpMethod` value
	'''
	if isinstance(method, str):
		return method.upper()

	import orthanc
	for name in ('GET', 'POST', 'PUT', 'DELETE'):
		if method == getattr(orthanc.HttpMethod, name, None):
			return name
	return ''


def session_request_filter(conf=None, direct_scheme='http'):
	'''	Incoming-request filter: refuses a state-changing request whose only credential is the session
		cookie unless it comes from this server's origin
	'''
	def request_filter(uri, **request):
		reason = csrf_refusal(_http_method_name(request.get('method')), request.get('headers') or {},
			conf, direct_scheme)
		if reason:
			logger.warning('Refused %s: %s' % (uri, reason))
			return False
		return True
	return request_filter


def init_session_endpoints(sonador_manager, conf_sonador):
	'''	Register the launch and logout routes and the request filter
	'''
	import json
	import orthanc

	direct_scheme = 'https' if json.loads(orthanc.GetConfiguration()).get('SslEnabled') else 'http'
	SessionLaunchView, SessionLogoutView = _launch_views()
	orthanc.RegisterRestCallback(LAUNCH_URL, SessionLaunchView.as_view(
		sonador_manager=sonador_manager, conf=conf_sonador, direct_scheme=direct_scheme))
	orthanc.RegisterRestCallback(LOGOUT_URL, SessionLogoutView.as_view(
		conf=conf_sonador, direct_scheme=direct_scheme))
	orthanc.RegisterIncomingHttpRequestFilter(session_request_filter(conf_sonador, direct_scheme))
