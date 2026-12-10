import abc, json, posixpath, logging, traceback
from collections import namedtuple
import orthanc

import client.apisettings as gcapicodes
from client.errors import ConfigurationError, ResourceDoesNotExist

from sonador.serialization import SonadorJsonEncoder

from sonador_orthanc_common.servers import ResponseLikeObject, local_orthanc_apiurl

from ..cache.web import ResourceBaseMixin
from .base import OrthancBaseView


logger = logging.getLogger(__name__)


# Identifiers of a resource resolved from the index, copied out of the session that read them
ResolvedResource = namedtuple('ResolvedResource', ('internalid', 'publicid', 'resourcetype'))


def releases_session(method):
	'''	Mark a resource request method that runs without a database session: the resource is
		resolved, its identifiers are copied, and the session is closed before the method is called.
		The method receives `session=None` and a `ResolvedResource`.
	'''
	method.releases_session = True
	return method


class SonadorResourceMixin(ResourceBaseMixin):
	'''	View mixin class which provides methods for working with Orthanc resources from the 
		Sonador resource cache.
	'''
	sonador_manager = None
	resource_base = None
	sessionmaker = None
	resource_cachemodel = None

	def init_sonador_resource_mixin(self, *args, **kwargs):
		'''	Initialize Sonador Resource mixin properties. Validate Sonador Manager, Sessionmaker,
			resource base, and resource cachemodel. Also calls init_resource_mixin
			from the parent class. 
		'''
		if not self.sonador_manager:
			raise ConfigurationError(
				'Unable to initialize view %s, invalid Sonador manager instance' % type(self).__name__)
		if not self.resource_base:
			raise ConfigurationError('Unable to initialize view %s, invalid resource endpoint' % type(self).__name__)
		if not self.resource_cachemodel:
			raise ConfigurationError('Unable to initialize view %s, invalid resource cache model' % type(self).__name__)
		if not self.sessionmaker:
			raise ConfigurationError('Unable to initialize view %s, invalid session maker instance' % type(self).__name__)

		self.init_resource_mixin(*args, 
			resource_type=self.resource_cachemodel.type, resource_code=self.resource_cachemodel.code, **kwargs)

	def orthanc_resource_json(self, session, resource, *args, response=None, **kwargs):
		'''	Retrieve JSON data for the provided patient instance
		'''
		response = response or {}

		# Retrieve resource JSON
		r = ResponseLikeObject(orthanc.RestApiGet(
			local_orthanc_apiurl(posixpath.join(self.resource_base, resource.publicid), query_params=self.GET)))

		# Add patient data and private tags to response
		response.update(r.json())
		rp = session.query(self.resource_cachemodel.privatetags_resource_model).get(resource.publicid)
		if rp: response['MainDicomTags'].update(rp.orthanc)
		
		# Add extended JSON attributes
		self.orthanc_json_extended_attrs(response, session=session, resource=resource, **kwargs)
		return response

	@abc.abstractmethod
	def orthanc_json_extended_attrs(self, response, session=None, resource=None, **kwargs):
		'''	Add additional paramters to JSON response, based on request options
		'''


class SonadorResourceBaseView(SonadorResourceMixin, OrthancBaseView):
	''' View instance which can be used to work with Orthanc resources.
	'''
	def setup(self, output, uri, request, *args, **kwargs):
		''' Parse request options
		'''
		request = request or {}
		super().setup(output, uri, request, *args, **kwargs)
		self.init_sonador_resource_mixin(*args, **kwargs)
		
		# Retrieve URL query parameters from request
		self.GET = self.request.get('get', {})

	@releases_session
	def delete_resource(self, session, resource, *args, response=None, **kwargs):
		'''	Delete resource instance. Runs after the request's session has been closed: the native
			delete returns only once the index transaction and every storage removal have finished.
		'''
		response = response or {}

		# Delete patient resource
		r = ResponseLikeObject(orthanc.RestApiDelete(
			local_orthanc_apiurl(posixpath.join(self.resource_base, resource.publicid), query_params=self.GET)))
		if r.text:
			response.update(r.json())

		return response

	def _execute_resource_request(self, callable, output, uri, request, *args, 
			emsg_404='Resource uid=%s does not exist', emsg_500='Server error (uid=%s). Error: "%s".', **kwargs):
		'''	Attempt to execute the provided resource request.
		'''
		response = kwargs.get('response') or {}

		try:
			if getattr(callable, 'releases_session', False):

				# Return the connection to the pool before the call. Only scalar identifiers leave the
				# session, so nothing in the call can lazy-load and check a connection out again.
				with self.sessionmaker() as session:
					r = self.get_resource(session, *args, **kwargs)
					r = ResolvedResource(r.internalid, r.publicid, r.resourcetype)

				return self.send_response(
					json.dumps(callable(None, r, *args, response=response, **kwargs), cls=SonadorJsonEncoder))

			with self.sessionmaker() as session:
				r = self.get_resource(session, *args, **kwargs)
				return self.send_response(
					json.dumps(callable(session, r, *args, response=response, **kwargs), cls=SonadorJsonEncoder))

		except ResourceDoesNotExist as err:
			response.update({
				# Parenthesized so the fallback applies to the UID rather than to the
				# formatted message: "%" binds tighter than "or".
				gcapicodes.ERROR: emsg_404 % (self.get_resource_uid(*args, **kwargs) or '(none)'),
				gcapicodes.STATUS: gcapicodes.FAIL
			})
			return self.http404_resource_not_found(response=response)

		except Exception as err:
			response.update({
				# emsg_500, not emsg_404: the callers supply a two-placeholder 500 template
				# and emsg_404 carries a single placeholder, so formatting it with the
				# (uid, error) pair raised TypeError from inside the handler instead of
				# returning the intended 500 JSON body.
				gcapicodes.ERROR: emsg_500 % (self.get_resource_uid(*args, **kwargs) or '(none)', err),
				gcapicodes.STATUS: gcapicodes.FAIL,
			})
			logger.error('Unable to execute operation for resource=%s due to an error. Error="%s"\nTraceback: %s'
				% (self.get_resource_uid(*args, **kwargs) or '(none)', err, traceback.format_exc()))

			return self.send_response(json.dumps(response, cls=SonadorJsonEncoder), status_code=500)

	def get(self, output, uri, request, *args, **kwargs):
		''' Retrieve resource data
		'''		
		return self._execute_resource_request(self.orthanc_resource_json, output, uri, request, *args, 
			emsg_500='Unable to retrieve resource uid=%s. Error:\n%s', **kwargs)

	def delete(self, output, uri, request, *args, **kwargs):
		'''	Delete resource instance. Where deferred deletion is enabled, a request with
			`Prefer: respond-async` is accepted as a deletion job and answers 202. A synchronous request
			for a resource with an open job answers 409.
		'''
		from ..deferred import runtime as deferred_runtime
		rt = deferred_runtime.CURRENT
		if rt is not None:
			from ..deferred import jobs as deferred_jobs
			from ..deferred.web import prefers_respond_async, accept_deferred, answer_refusal, open_job_refusal
			uid = self.get_resource_uid(*args, **kwargs)
			if rt.settings.Enable and prefers_respond_async(self.request_headers):
				with self.sessionmaker() as session:
					h, existing = deferred_jobs.resolve(session, uid)
				if existing is None and (h is None or h.level != self.resource_cachemodel.code):
					return answer_refusal(self, deferred_jobs.Refusal(404, deferred_jobs.REASON_UNKNOWN, 'Unknown resources', Resources=[uid]))
				return accept_deferred(self, request, [uid], header_form=True)
			with self.sessionmaker() as session:
				job = deferred_jobs.excluded_job(session, uid)
			if job is not None:
				return answer_refusal(self, open_job_refusal(job))

		return self._execute_resource_request(self.delete_resource, output, uri, request, *args, 
			emsg_500='Unable to delete resource uid=%s due to a server error. Error:\n%s', **kwargs)