'''	Base views for DICOMweb extension endpoints which address one study or series by its DICOM UID,
	then redirect to the resource's Orthanc API URL or act on it within the plugin.
'''
import abc, logging, json, traceback

import client.apisettings as gcapicodes
from client.errors import ResourceDoesNotExist

from sonador.serialization import SonadorJsonEncoder

from ..db.cache import CacheStudy, CacheSeries

from ..cache.web.base import CacheBaseView
from .dicomweb import DicomResourceMixin

logger = logging.getLogger(__name__)


class DicomResourceBaseView(DicomResourceMixin, CacheBaseView):
	'''	Resolves a DICOM UID to an imaging resource and reports errors uniformly.

		Defines no HTTP handlers. dispatch() resolves handlers by method name and
		OrthancBaseView.setup aliases head to get, so a handler declared here would make every
		subclass answer that verb.

		Authorization is enforced outside of these views, by the orthanc-authorization plugin
		consulting the Sonador ACL system. The views verify resource existence only.

		@attr sonador_manager (Sonador Manager instance): Orthanc Sonador manager instance
		@attr sessionmaker (SQLAlchemy sessionmaker class): session maker instance to be
			used for creating database connections/sessions.
		@attr operation (str): verb used in the 500 error message
	'''
	operation = 'process'

	def setup(self, output, uri, request, *args, **kwargs):
		super().setup(output, uri, request, *args, **kwargs)

		# Ensure required components are present
		self.init_resource_mixin(*args, **kwargs)

	@abc.abstractmethod
	def get_object(self, session, *args, **kwargs):
		'''	Retrieve the imaging resource addressed by the request. get_object must call
			get_resource, which verifies that the resource exists before the imaging resource
			instance is retrieved.

			@returns sonador.imaging.orthanc.base.ImagingResource subclass
		'''

	def resource_not_found(self, err):
		'''	Answer 404 with a JSON body. http404_resource_not_found forwards unknown keyword
			arguments to send_response, so the error goes in through response=.
		'''
		return self.http404_resource_not_found(response={
			gcapicodes.ERROR: str(err), gcapicodes.STATUS: gcapicodes.FAIL })

	def resource_error(self, err, *args, **kwargs):
		'''	Log the error with its traceback and answer 500 with a JSON body
		'''
		emsg = 'Unable to %s resource=%s uid=%s. Error:\n%s' % (
			self.operation, self.resource_type, self.get_resource_uid(*args, **kwargs), err)
		logger.error('%s\n%s' % (emsg, traceback.format_exc()))

		return self.send_response(json.dumps({
			gcapicodes.ERROR: emsg,
			gcapicodes.STATUS: gcapicodes.FAIL,
		}, cls=SonadorJsonEncoder), status_code=500)


class DicomResourceRedirectView(DicomResourceBaseView):
	'''	Resolves a DICOM UID and redirects the caller to an Orthanc API URL of the resource.

		@attr redirect_status_code (int): status code of the redirect. Declared as a class
			attribute so that it remains settable through as_view(), which rejects any keyword
			that is not already an attribute of the class.
	'''
	redirect_status_code = 307

	@abc.abstractmethod
	def get_redirect_path(self, obj):
		'''	Orthanc API path, relative to the API root, to which the caller is redirected

			@input obj: imaging resource returned by get_object
		'''

	def redirect(self, *args, **kwargs):
		'''	Verify that the resource exists, then redirect to its Orthanc API URL on the public origin
		'''
		try:
			with self.sessionmaker() as session:
				obj = self.get_object(session, *args, **kwargs)

			return self.send_response('', status_code=self.redirect_status_code, headers={
				'Location': obj.pacs.orthanc_apiurl_fqdn(self.get_redirect_path(obj), internal_dns=False)
			})

		except ResourceDoesNotExist as err:
			return self.resource_not_found(err)

		except Exception as err:
			return self.resource_error(err, *args, **kwargs)


class DicomStudyObjectMixin:
	'''	Addresses a study: resource identifiers and retrieval of the imaging study
	'''
	resource_type = CacheStudy.type
	resource_code = CacheStudy.code

	def get_object(self, session, *args, **kwargs):
		r = self.get_resource(session, *args, **kwargs)
		return self.sonador_manager.get_internal_imageserver().get_study(r.publicid)


class DicomSeriesObjectMixin:
	'''	Addresses a series: resource identifiers and retrieval of the imaging series
	'''
	resource_type = CacheSeries.type
	resource_code = CacheSeries.code

	def get_object(self, session, *args, **kwargs):
		r = self.get_resource(session, *args, **kwargs)
		return self.sonador_manager.get_internal_imageserver().get_series(r.publicid)
