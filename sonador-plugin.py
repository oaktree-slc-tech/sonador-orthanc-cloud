import six, os, json, logging, pprint, threading, itertools, requests, traceback, posixpath
import inspect, numbers
import orthanc

from confluent_kafka import Producer

from client.errors import ConfigurationError

from sonador.apisettings import DicomDatetimePairKey, \
	IMAGING_SERVER_RESOURCE_IMAGE, IMAGING_SERVER_RESOURCE_SERIES, IMAGING_SERVER_RESOURCE_STUDY, IMAGING_SERVER_RESOURCE_PATIENT, \
	IMAGING_SERVER_RESOURCE_SUPPORTED, DCMHEADER_SERIES_INSTANCE_UID, DCMHEADER_STUDY_ID, DCMHEADER_PATIENT_ID, IMAGING_SERVER_UID_REGEX
from sonador.servers import SonadorServer, SonadorImagingServer

from sonador_orthanc_common.apisettings import ORTHANC_CONFIG_SECTION_DICT

from sonador_orthanc.apisettings import ORTHANC_CONFIG_SECTION_DICOMWEB, \
	ORTHANC_CONFIG_SECTION_POSTGRES, ORTHANC_CONFIG_SECTION_SONADOR, \
	ORTHANC_SERVER_ID as KTAG_ORTHANC_SERVER_ID, \
	ORTHANC_SERVER_RESOURCE as KTAG_ORTHANC_SERVER_RESOURCE, \
	ORTHANC_SERVER_SOURCE as KTAG_ORTHANC_SERVER_SOURCE, \
	ORTHANC_SERVER_DICOM as KTAG_ORTHANC_SERVER_DICOM, \
	ORTHANC_DEFAULT_ENCODING, \
	SONADOR_RESOURCE_UPDATE_PATIENT, SONADOR_RESOURCE_UPDATE_STUDY, SONADOR_RESOURCE_UPDATE_SERIES, \
	SONADOR_RESOURCE_DELETE_PATIENT, SONADOR_RESOURCE_DELETE_STUDY, SONADOR_RESOURCE_DELETE_SERIES, \
	SONADOR_CONF_PRIVATE_TAGS, SONADOR_CONF_DATETIME_TAGS, SONADOR_CONF_KAFKA, \
	SONADOR_CACHE_URL_ROOT, SONADOR_CACHE_TAGS_URL
from sonador_orthanc.helpers import init_sonador_server
from sonador_orthanc.manager import SonadorServerManager, \
	TIMER_30S, TIMER_MINUTE, TIMER_10MIN, TIMER_30MIN, TIMER_HOUR, TIMER_DAILY
from sonador_orthanc.cache.helpers import orthanc_conf_privatedict, orthanc_conf_privatetags

logger = logging.getLogger(__name__)

KAFKA_TIMEOUT_DEFAULT = 10


orthanc.LogWarning('Sonador/Orthanc integration plugin enabled')


# Load configuration and extract API connection parameters
CONF = json.loads(orthanc.GetConfiguration())
CONF_SONADOR = CONF.get(ORTHANC_CONFIG_SECTION_SONADOR, {})
CONF_POSTGRESQL = CONF.get(ORTHANC_CONFIG_SECTION_POSTGRES, {})
CONF_DICOMWEB = CONF.get(ORTHANC_CONFIG_SECTION_DICOMWEB, {})

# Private DICOM Tags
CONF_DICOM_PRIVATEDICT = orthanc_conf_privatedict(CONF)
CONF_DICOM_PRIVATETAGS = orthanc_conf_privatetags(CONF)


# Kafka Configuration
#
# This is a presence check only -- whether the plugin publishes at all. The block itself is
# parsed once, by `kafka_helpers.build_producer_config` under `init_kafka_producer`, which
# validates the server list and the optional transport-security settings and raises here, in
# the Orthanc startup path, if they cannot work.
CONF_KAFKA = CONF_SONADOR.get(SONADOR_CONF_KAFKA, {})
if CONF_KAFKA:

	from sonador_orthanc import kafka

	# Initialize kafka producer
	KAFKA_PRODUCER = kafka.init_kafka_producer(CONF)

else: KAFKA_PRODUCER = None


# Initialize Sonador API client and check that all required authentication
# components are present (Sonador API clients should authenticate with API tokens)
if not CONF_SONADOR:
	raise ValueError('Invalid configuration, unable to locate Sonador section of configuration')

SONADOR_SERVER, ORTHANC_SONADOR_SERVERID = init_sonador_server(CONF_SONADOR)
ORTHANC_SONADOR_MANAGER = SonadorServerManager(SONADOR_SERVER, ORTHANC_SONADOR_SERVERID,
	conf=CONF_SONADOR, private_tags_dict=CONF_DICOM_PRIVATEDICT, kafka_producer=KAFKA_PRODUCER)

# Register/update Orthanc configuration with Sonador
ORTHANC_SONADOR_MANAGER.register_server()



# Sonador/Orthanc Integration: manage configured DICOM modalities and DICOMweb remotes.


# Retrieve Sonador configuration for the imaging server
from sonador_orthanc.helpers import init_fetch_sonador_configuration_callback

fetch_sonador_configuration = init_fetch_sonador_configuration_callback(CONF, ORTHANC_SONADOR_MANAGER)
ORTHANC_SONADOR_MANAGER.register_recurring_task(TIMER_10MIN, fetch_sonador_configuration)


# Initialize PostgreSQL Database Connections and Sonador Tables
if not CONF_POSTGRESQL:
	raise ConfigurationError('Unable to initialize Sonador / Orthanc plugin. Sonador integration '
		+ 'requires an external database and that the PostgreSQL extension be enabled.')


from sonador_orthanc.helpers import init_postgresdb_conn
from sonador_orthanc.db.base import DbBase, AutoDbBase

# Initialize database connection
ORTHANC_SQLENGINE, OrthancSession = init_postgresdb_conn(CONF_POSTGRESQL)


def orthanc_db_onstart(changeType, level, resource):
	'''	Initialize database tables and AutoDb tables after server startup
	'''
	import sonador_orthanc.db.displayattr
	import sonador_orthanc.db.deferred
	import sonador_orthanc.db.deletion
	import sonador_orthanc.db.configuration
	import sonador_orthanc.db.reconcile

	DbBase.metadata.create_all(bind=ORTHANC_SQLENGINE, checkfirst=True)
	AutoDbBase.prepare(autoload_with=ORTHANC_SQLENGINE)


ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STARTED, orthanc_db_onstart)



# Orthanc Server Event Handlers

if KAFKA_PRODUCER != None:

	from sonador_orthanc import kafka
	kafka.init(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)


# Server manager start/stop callbacks

def orthanc_sonador_onstart(changeType, level, resource):
	'''	Initialize Orthanc/Sonador inegration. Handle server state changes.

		@event startup: Initialize the server configuration and background timers.
	'''
	# Initialize Sonador remote configuration agent
	orthanc.LogWarning('Start Sonador Server Manager scheduler')
	try:

		# Initialize system DICOMweb endpoints
		import sonador_orthanc.web.dicomweb as sonador_dicomweb
		sonador_dicomweb.init_dcmweb_system_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)

		fetch_sonador_configuration()
		ORTHANC_SONADOR_MANAGER.start()

	except Exception as err:
		logger.error('Unable to start Sonador server manager. Error:\n%s.\nTraceback:\n%s'
			% (err, traceback.format_exc()))


def orthanc_sonador_onstop(changeType, level, resource):
	'''	Orthanc/Sonador integration teardown

		@event shutdown: Stop all background timers
	'''
	orthanc.LogWarning('Stop Sonador Server Manager scheduler')
	ORTHANC_SONADOR_MANAGER.stop()


# Deferred deletion stops first, so that its worker releases its jobs and its process is marked
# stopped whatever happens in the callbacks after it
DEFERRED_RUNTIME = None


def orthanc_deferred_onstop(changeType, level, resource):
	if DEFERRED_RUNTIME is not None:
		DEFERRED_RUNTIME.stop()


ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STOPPED, orthanc_deferred_onstop)
ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STARTED, orthanc_sonador_onstart)
ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STOPPED, orthanc_sonador_onstop)



# Internal Sonador API REST endpoints

# Server Change Events. These endpoints trigger the Sonador "update" and "delete" events for a
# resource. The Lua script calls the PUT ("update") form. Removals reach the cache through
# Orthanc's "deleted" change, which the Python plugin receives for every level; the DELETE form
# remains for triggering a cache removal by hand.
from sonador_orthanc.web.events import OrthancEventView

orthanc.RegisterRestCallback('/sonador/internal/patient/change/(.*)', OrthancEventView.as_view(
	servermanager=ORTHANC_SONADOR_MANAGER, update_event_type=SONADOR_RESOURCE_UPDATE_PATIENT,
	delete_event_type=SONADOR_RESOURCE_DELETE_PATIENT, resource_class=orthanc.ResourceType.PATIENT))
orthanc.RegisterRestCallback('/sonador/internal/study/change/(.*)', OrthancEventView.as_view(
	servermanager=ORTHANC_SONADOR_MANAGER, update_event_type=SONADOR_RESOURCE_UPDATE_STUDY,
	delete_event_type=SONADOR_RESOURCE_DELETE_STUDY, resource_class=orthanc.ResourceType.STUDY))
orthanc.RegisterRestCallback('/sonador/internal/series/change/(.*)', OrthancEventView.as_view(
	servermanager=ORTHANC_SONADOR_MANAGER, update_event_type=SONADOR_RESOURCE_UPDATE_SERIES,
	delete_event_type=SONADOR_RESOURCE_DELETE_SERIES, resource_class=orthanc.ResourceType.SERIES))


# Browser session for the Orthanc web applications: Sonador opens them through /sonador/launch,
# which stores the user's session token in a cookie
from sonador_orthanc.web.session import init_session_endpoints
init_session_endpoints(ORTHANC_SONADOR_MANAGER, CONF_SONADOR)



# PostgreSQL Resource Cache: Enable API Routes and Resource Indexing

def orthanc_cache_onstart(changeType, level, resource):
	'''	Initialize Sonador resource cache, endpoints, and scheduled tasks
	'''	
	import sonador_orthanc.db.cache as sonador_cachedb
	import sonador_orthanc.cache as sonador_cache 

	
	# Initialize Sonador Resource Cache, retrieve DICOM tag structures
	CACHE_DICOMTAGS,_, CACHE_DICOM_PRIVATETAGS, CONF_DICOM_DATETIME_TAGS = sonador_cache.init(
		CONF, ORTHANC_SONADOR_MANAGER, ORTHANC_SQLENGINE, OrthancSession,
		conf_dcm_privatedict=CONF_DICOM_PRIVATEDICT, conf_dcm_privatetags=CONF_DICOM_PRIVATETAGS)

	
	# Enable DICOMweb endpoint overrides
	if CONF_DICOMWEB and CONF_DICOMWEB.get('Enable'):

		import sonador_orthanc.web.dicomweb as sonador_dicomweb

		# Initialize cached DICOMweb study list endpoint
		sonador_dicomweb.init_cached_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_ext_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_auth_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_distortionfilter_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_worklist_endpints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_download_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_manage_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
		sonador_dicomweb.init_index_endpoints(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession,
			dcm_privatetags=CACHE_DICOM_PRIVATETAGS, dcm_datetags=CONF_DICOM_DATETIME_TAGS)


	# Comments
	from sonador_orthanc.web import comments as sonador_ext_comments
	sonador_ext_comments.init_comments(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
	
	# Distortion filter
	from sonador_orthanc.web.distortionfilter import DistortionFilterDeviceManagementView, DistortionFilterDeviceRestView, DistortionFilterView

	orthanc.RegisterRestCallback(r'/groups/[0-9]+/distortion-filter/devices',
		DistortionFilterDeviceManagementView.as_view(sonador_manager=ORTHANC_SONADOR_MANAGER, sessionmaker=OrthancSession))
	orthanc.RegisterRestCallback(r'/groups/[0-9]+/distortion-filter/devices/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}',
		DistortionFilterDeviceRestView.as_view(sonador_manager=ORTHANC_SONADOR_MANAGER, sessionmaker=OrthancSession))
	orthanc.RegisterRestCallback(r'/groups/[0-9]+/distortion-filter/([0-9a-fA-F]{8}\-?){5}',
		DistortionFilterView.as_view(sonador_manager=ORTHANC_SONADOR_MANAGER, sessionmaker=OrthancSession))

	# Tags
	from sonador_orthanc.web.tag import TagItemManagementView, TagItemRestView

	orthanc.RegisterRestCallback(r'/groups/[0-9]+/tags',
		TagItemManagementView.as_view(sessionmaker=OrthancSession, sonador_manager=ORTHANC_SONADOR_MANAGER))
	orthanc.RegisterRestCallback(r'/groups/[0-9]+/tags/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}',
		TagItemRestView.as_view(sessionmaker=OrthancSession, sonador_manager=ORTHANC_SONADOR_MANAGER))

	# Display Attributes (overlay attributes curated per group)
	from sonador_orthanc.web.displayattr import DisplayAttributeManagementView, DisplayAttributeRestView, DisplayAttributeAggregateView

	orthanc.RegisterRestCallback(r'/groups/[0-9]+/display-attributes',
		DisplayAttributeManagementView.as_view(sessionmaker=OrthancSession, sonador_manager=ORTHANC_SONADOR_MANAGER))
	orthanc.RegisterRestCallback(r'/groups/[0-9]+/display-attributes/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}',
		DisplayAttributeRestView.as_view(sessionmaker=OrthancSession, sonador_manager=ORTHANC_SONADOR_MANAGER))
	orthanc.RegisterRestCallback(r'/display-attributes',
		DisplayAttributeAggregateView.as_view(sessionmaker=OrthancSession, sonador_manager=ORTHANC_SONADOR_MANAGER))

	
	# Sonador authentication and access control endpoints
	from sonador_orthanc import auth as sonador_auth
	sonador_auth.init_auth(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)


	# Sonador worklists
	from sonador_orthanc import worklist as sonador_worklist
	sonador_worklist.init_reviewer_worklist(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)


	# Cache C-FIND handlers
	from sonador_orthanc.tasks.find import DicomCacheCFindCallback

	orthanc.RegisterFindCallback(DicomCacheCFindCallback.as_callback(
		sessionmaker=OrthancSession, cache_dicomtags=CACHE_DICOMTAGS))
	


ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STARTED, orthanc_cache_onstart)


def orthanc_sysinfo_onstart(changeType, level, resource):
	'''	Initialize Orthanc system info and status endpoints
	'''
	from sonador_orthanc.web.system import SonadorOrthancSystemReportView, SonadorOrthancSystemStatusView, \
		SonadorOrthancDicomTagsView

	orthanc.LogWarning('Enable Sonador/Orthanc system views')

	orthanc.RegisterRestCallback(
		'/system', SonadorOrthancSystemReportView.as_view(orthanc_conf=CONF, sonador_manager=ORTHANC_SONADOR_MANAGER))
	orthanc.RegisterRestCallback('/system/status', SonadorOrthancSystemStatusView.as_view(
			sonador_manager=ORTHANC_SONADOR_MANAGER, sessionmaker=OrthancSession))
	orthanc.RegisterRestCallback(SONADOR_CACHE_TAGS_URL, SonadorOrthancDicomTagsView.as_view(
		sonador_manager=ORTHANC_SONADOR_MANAGER, sessionmaker=OrthancSession))


ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STARTED, orthanc_sysinfo_onstart)



# Server configuration stored in the Orthanc database, changed by administrators while the server runs
def orthanc_configuration_onstart(changeType, level, resource):
	import sonador_orthanc.db.configuration
	from sonador_orthanc.web.configuration import init_configuration_endpoints
	init_configuration_endpoints(ORTHANC_SONADOR_MANAGER, OrthancSession)


ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STARTED, orthanc_configuration_onstart)



# Deferred resource deletion. Started only when `Sonador.DeferredDelete` or `Sonador.Storage` is
# configured; with neither, nothing of it runs. Its stop callback is registered above, ahead of the
# server manager's.
def orthanc_deferred_onstart(changeType, level, resource):
	global DEFERRED_RUNTIME
	from sonador_orthanc.deferred.runtime import init_deferred

	try:
		DEFERRED_RUNTIME = init_deferred(CONF, ORTHANC_SONADOR_MANAGER, OrthancSession)
	except Exception as err:
		logger.error('Unable to start deferred deletion. Error:\n%s.\nTraceback:\n%s' % (err, traceback.format_exc()))


ORTHANC_SONADOR_MANAGER.register_serverchange_callback(
	orthanc.ChangeType.ORTHANC_STARTED, orthanc_deferred_onstart)
