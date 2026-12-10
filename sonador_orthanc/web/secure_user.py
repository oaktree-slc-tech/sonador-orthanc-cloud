'''	Mixins and view instances which allow for requests to secured/scoped by user or group permissions.
'''
import logging, traceback, abc

from client import apisettings as capi
from client.errors import ConfigurationError, ResourceDoesNotExist, ClientOperationError

from sonador.apisettings.base import IMAGING_SERVER_GROUP_UID_REGEX
from sonador.servers.auth import SonadorUser, SonadorGroupCollection, ACL_PERM_QUERY
from sonador.errors import soandor_clientexception_server_errors

from ..apisettings import SONADOR_SESSION_COOKIE
from .session import lookup_cookie

logger = logging.getLogger(__name__)


class UserContextMixin:
	'''	Mixin class which provides methods to retrieve a Sonador user context using
		the Sonador authentication token.

		@property user (SonadorUser): user instance associated with the request. Retrieved
			from Sonador by identifying the authorization credential.
		@property groups (SonadorGroupCollection): groups to which the user belongs.
	'''
	def get_user_creds(self, request, *args, **kwargs):
		'''	Retrieve user credential from the request, as a (type, value) pair. In order:
			* the authorization header: 'api-token <token-value>' or 'Bearer <token-value>'
			* a token in the query string, then in a "token" header
			* the session cookie set by the launch route (`web.session`)
		'''
		headers = request.get('headers', {}) or {}

		# Parse credentials from request headers
		if headers.get('authorization', ''):
			creds = headers.get('authorization', '').split(' ')

		else:
			_token = (request.get('get', {}) or {}).get('token') or headers.get('token') \
				or lookup_cookie(headers.get('cookie'), SONADOR_SESSION_COOKIE)
			if not _token:
				raise ConfigurationError('Unable to retrive credentials from request')

			# Determine type of token
			if _token.startswith('h:'):
				_type = capi.AUTH_TOKEN_BEARER
			else:
				_type = capi.AUTH_API_ACCESS_TOKEN

			creds = (_type, _token)
		
		if len(creds) != 2:
			raise ValueError('Unable to retrieve user context, invalid credentials "%s"' % creds)

		return creds

	def init_user_context(self, request, *args, **kwargs):
		'''	Retrieve the user context for the view instance
		'''
		if not getattr(self, 'sonador_manager', None):
			raise ConfigurationError('Unable to retrieve user context, invalid Sonador manager instance')

		# Retrieve image server reference
		_iserver = self.sonador_manager.get_internal_imageserver()

		# Retrieve user context from Sonador to scope request
		self.user = kwargs.get('user') or request.get('user')
		if self.user is None:
			creds = self.get_user_creds(request, *args, **kwargs)
			_context = _iserver.admin_verify_user_credentials(creds[0], creds[1])
			self.user = SonadorUser(_iserver, _context.get('user', {}))
		
		# Retrieve user groups
		self.groups = SonadorGroupCollection(_iserver, self.user._objectdata.get('groups', []))


def _lookup_principals(iserver, uids, execute, kind):
	'''	Resolve Sonador users or groups by id through `execute(iserver, uids)`, which returns a
		collection. The bulk lookup is tried first; if Sonador refuses it, each id is looked up on its
		own so one id Sonador no longer knows (a deleted group whose policies still exist, for
		instance) does not leave every other principal unresolved. Ids that cannot be resolved are
		logged and left out.

		@returns collection or None when nothing could be resolved
	'''
	uids = list(uids)

	def _refused(err):
		# Sonador answers 400 when an id is not one it knows. Anything else (Sonador unreachable, a
		# credential problem) is not about the ids and is raised, so the request fails instead of
		# silently describing nobody.
		status = getattr(err, 'http_code', None) or (getattr(err, 'details', None) or {}).get('status-code')
		if status != 400:
			raise err

	try:
		return execute(iserver, uids)
	except ClientOperationError as err:
		_refused(err)
		logger.warning('Bulk %s lookup for ids=%s refused by Sonador (%s); resolving individually. Server response: %s'
			% (kind, uids, err, soandor_clientexception_server_errors(err)))

	collection = None
	unresolved = []

	for uid in uids:
		try:
			part = execute(iserver, [uid])
		except ClientOperationError as err:
			_refused(err)
			unresolved.append(uid)
			continue

		if collection is None:
			collection = part
		else:
			collection.extend(part)

	if unresolved:
		logger.error('Unable to retrieve %s data for ids=%s: not known to Sonador (removed from Sonador after '
			'policies were granted).' % (kind, unresolved))

	return collection


class UserLookupBaseMixin(abc.ABC):
	'''	Mixin class whcih providces methods to lookup user instances
	'''
	@abc.abstractmethod
	def _execute_user_lookup(self, user_uids):
		'''	Execute lookup for the provided UIDs
		'''

	def sonador_user_lookup(self, user_uids):
		'''	Lookup user data for the provided user UIDs
		'''
		_iserver = self.sonador_manager.get_internal_imageserver()
		return _lookup_principals(_iserver, user_uids, self._execute_user_lookup, 'user')


class UserLookupMixin(UserLookupBaseMixin):
	'''	Mixin class which provides methods to lookup user instances: lookup queries only retrieve
		users which are associated with the imaging server instance.
	'''
	def _execute_user_lookup(self, iserver, user_uids):
		return iserver.user_lookup(list(user_uids))


class AdminUserLookupMixin(UserLookupBaseMixin):
	'''	Mixin class which provides methods to lookup user instances: lookup queries retrieve
		any user registered on the Sonador platform.
	'''
	def _execute_user_lookup(self, iserver, user_uids):
		return iserver.server.admin_user_lookup(list(user_uids))


class GroupLookupBaseMixin(abc.ABC):
	'''	Mixin class whcih providces methods to lookup user instances
	'''
	@abc.abstractmethod
	def _execute_group_lookup(self, iserver, group_uids):
		'''	Execute lookup for the provided UIDs
		'''

	def sonador_group_lookup(self, group_uids):
		'''	Lookup group data for the provided UIDs
		'''
		_iserver = self.sonador_manager.get_internal_imageserver()
		return _lookup_principals(_iserver, group_uids, self._execute_group_lookup, 'group')


class GroupLookupMixin(GroupLookupBaseMixin):
	'''	Mixin class which provides methods to lookup group instances: lookup queries only retrieve
		groups which are associated with the imaging server instance.
	'''
	group_uid_regex = IMAGING_SERVER_GROUP_UID_REGEX

	def get_group_uid(self, *args, resource_uri=None, **kwargs):
		'''	Retrieve group UID FROM THE url

			@returns str or None: UID if there was a match, None otherwise
		'''
		resource_uri = resource_uri or self.uri
		guid_match = self.group_uid_regex.match(resource_uri)
		return guid_match.groupdict().get('group') if guid_match else None

	def _execute_group_lookup(self, iserver, group_uids):
		return iserver.group_lookup(list(group_uids))


class AdminGroupLookupMixin(GroupLookupBaseMixin):
	'''	Mixin class which provides methods to lookup group instances: lookup queries retrieve
		any group defined within the Sonador platform.
	'''
	def _execute_group_lookup(self, iserver, group_uids):
		return iserver.server.admin_group_lookup(list(group_uids))
