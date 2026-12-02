'''	Server configuration routes (oak-tree/medical-imaging/orthanc-sonador#65, contracts S-8 and S-10).

	* `GET /sonador/configuration`: every declared key
	* `GET`, `PUT` and `DELETE /sonador/configuration/{key}`

	Each key is one JSON object: `Key`, `Value`, `Default`, `Minimum`, `Maximum`, `IsSet`,
	`UpdatedAt`, `UpdatedBy`. `PUT` takes `{"Value": ...}`. An undeclared key answers 404; a value of
	the wrong type, or outside its limits, answers 400 with a message that names the limits, and
	nothing is written in either case.
'''
import json, logging, posixpath

from sonador.serialization import SonadorJsonEncoder

from .. import configuration as server_configuration
from .base import OrthancBaseView
from .admin import AdministratorRouteMixin, refusal

logger = logging.getLogger(__name__)

URL_ROOT = '/sonador/configuration'


class ConfigurationBaseView(AdministratorRouteMixin, OrthancBaseView):
	sonador_manager = None
	sessionmaker = None

	def answer(self, body, status_code=None):
		return self.send_response(json.dumps(body, cls=SonadorJsonEncoder), status_code=status_code)


class ConfigurationListView(ConfigurationBaseView):
	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		with self.sessionmaker() as session:
			return self.answer(server_configuration.describe_all(session))


class ConfigurationKeyView(ConfigurationBaseView):
	def key(self):
		return posixpath.basename(self.uri.rstrip('/'))

	def _unknown(self, key):
		return self.answer(refusal('Configuration key "%s" is not declared.' % key, 'unknown-key'), status_code=404)

	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		key = self.key()
		try:
			with self.sessionmaker() as session:
				return self.answer(server_configuration.describe_key(session, key))
		except server_configuration.UnknownKey:
			return self._unknown(key)

	def put(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		key = self.key()
		try:
			server_configuration.declared(key)
		except server_configuration.UnknownKey:
			return self._unknown(key)
		try:
			body = json.loads(self.body or b'{}')
		except ValueError:
			return self.answer(refusal('The body is not JSON.', 'invalid-body'), status_code=400)
		if not isinstance(body, dict) or set(body) != {'Value'}:
			return self.answer(refusal('The body must be {"Value": ...}.', 'invalid-body'), status_code=400)
		by = (self.requester() or {}).get('Username')
		try:
			with self.sessionmaker() as session:
				result = server_configuration.set_value(session, key, body['Value'], updated_by=by)
				session.commit()
		except ValueError as err:
			return self.answer(refusal(str(err), 'invalid-value'), status_code=400)
		logger.warning('Server configuration %s set to %r by %s' % (key, body['Value'], by))
		return self.answer(result)

	def delete(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		key = self.key()
		try:
			with self.sessionmaker() as session:
				result = server_configuration.reset_value(session, key)
				session.commit()
		except server_configuration.UnknownKey:
			return self._unknown(key)
		logger.warning('Server configuration %s reset to its default by %s' % (key, (self.requester() or {}).get('Username')))
		return self.answer(result)


def init_configuration_endpoints(sonador_manager, sessionmaker):
	import orthanc
	orthanc.RegisterRestCallback(URL_ROOT, ConfigurationListView.as_view(sonador_manager=sonador_manager, sessionmaker=sessionmaker))
	orthanc.RegisterRestCallback(URL_ROOT + r'/[A-Za-z0-9._-]+', ConfigurationKeyView.as_view(
		sonador_manager=sonador_manager, sessionmaker=sessionmaker))
