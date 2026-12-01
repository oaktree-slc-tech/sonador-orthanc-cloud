'''	Task methods for Orthanc maintenance
'''
import logging, json, posixpath, traceback
from collections import namedtuple
import orthanc

from sqlalchemy import String, any_, cast, delete as sql_delete, exists as sql_exists, func, select
from sqlalchemy.dialects.postgresql import ARRAY

from sonador.servers import SonadorServer
from sonador.imaging.orthanc import ImagingPatient, ImagingStudy, ImagingSeries

from ...db.internal import Resource, \
    ORTHANCDB_PATIENT_TYPE, ORTHANCDB_STUDY_TYPE, ORTHANCDB_SERIES_TYPE, ORTHANCDB_INSTANCE_TYPE
from ...db.cache import CachePatient, CacheStudy, CacheSeries, CacheInstance
from ...db.dcmext import CachePatientPrivateTags, CacheStudyPrivateTags, CacheSeriesPrivateTags
from ...db.helpers import cache_index_missing_resources, cache_index_ghosts

from ...manager import SonadorServerManager
from ...helpers import orthancserver_get_patient, orthancserver_get_study, orthancserver_get_series, \
	orthancserver_get_instance
from ...web.helpers import paginate_query_results

logger = logging.getLogger(__name__)


OpResults = namedtuple('OpResults', ('success', 'count', 'err'))


def cache_index_patient(sonador_manager: SonadorServerManager, session, uid, commit=True, **kwargs):
	'''	Add a patient to the Sonador cache

		@returns tuple: CachePatient, ImagingPatient
	'''
	p = orthancserver_get_patient(sonador_manager, uid)
	return CachePatient.index(session, p, commit=commit, **kwargs), p


def cache_bulk_index_patients(sonador_manager: SonadorServerManager, sessionmaker, db_patients=None, batch_size=100, limit=None, offset=None, **kwargs):
	'''	Bulk import of DICOM patient data into the Sonador resource cache
	'''
	try:
		opcount = 0

		with sessionmaker() as session:
			db_patients = db_patients or session.query(Resource).filter_by(resourcetype=ORTHANCDB_PATIENT_TYPE)
			db_patients_count = len(paginate_query_results(db_patients, offset, limit)) if (limit or offset) \
				else db_patients.count()
			logger.warning('Begin bulk index of DICOM patient data: queue-size="%s"' % db_patients_count)

			for r_db in (paginate_query_results(db_patients, offset, limit) if (limit or offset) else db_patients):

				# Index patient, increment batch counter
				cp, p = cache_index_patient(sonador_manager, session, r_db.publicid, commit=False, **kwargs)
				opcount += 1
				
				# Commit records to database at end of batch
				if opcount % batch_size == 0:
					session.commit()
					logger.warning('Bulk DICOM patient data committed to resource cache: progress=%s/%s' % (opcount, db_patients_count))

				logger.debug('Import of patient (uid="%s") to cache successful: patient-id="%s" patient-name="%s"' 
					% (p.pk, p.patientid, p.patient_name))

			session.commit()
			session.flush()

		return OpResults(True, opcount, None)
	
	except Exception as err:
		logger.error('Unable to complete indexing of patient records. Error:\n%s' % err)
		return OpResults(False, opcount, err)


def cache_syncdb_index_patients(sonador_manager: SonadorServerManager, sessionmaker, db_patients=None, cache_patients_ghosts=None, 
		batch_size=100, limit=1000, offset=0, **kwargs):
	'''	Synchronize Orthanc's resource database with the Sonador Resource cache.

		1. Patient records present in the Resources, but not in CachePatient table are propagated to the cache.
		2. Patient records present in CachePatient, but no longer in Resources are pruned.
	'''
	with sessionmaker() as session:

		# Determine missing patients and ghosted patients
		db_patients = db_patients or cache_index_missing_resources(session, CachePatient)
		cache_patients_ghosts = cache_patients_ghosts or cache_index_ghosts(session, CachePatient)

		logger.warning('Synchronize DICOM patients resources to Sonador resource cache: missing-patients="%s" ghosted-patients="%s"' % (
			db_patients.count(), cache_patients_ghosts.count(),
		))

		# Bulk index patients
		if db_patients.count():
			cache_bulk_index_patients(sonador_manager, sessionmaker, db_patients=db_patients,
				batch_size=batch_size, limit=limit, offset=offset, **kwargs)

		# Remove ghosted patient records (records present in cache, but no longer on the server)
		for g in cache_patients_ghosts.all():
			remove_cache_resource(sonador_manager, sessionmaker, CachePatient, g.uid)


def cache_index_study(sonador_manager: SonadorServerManager, session, uid, commit=True, link=True, **kwargs):
	'''	Add a study to the Sonador cache

		@returns tuple: CacheStudy, ImagingStudy
	'''
	s = orthancserver_get_study(sonador_manager, uid)
	return CacheStudy.index(session, s, commit=commit, link=link, **kwargs), s


def cache_bulk_index_studies(sonador_manager: SonadorServerManager, sessionmaker, db_studies=None, batch_size=100, limit=None, offset=None, **kwargs):
	'''	Bulk import of  DICOM study data into the Sonador resource cache

		@returns bool: True if the operation completes successfully, False if there was an error
	'''
	opcount = 0

	try:
		

		with sessionmaker() as session:
			db_studies = db_studies or session.query(Resource).filter_by(resourcetype=ORTHANCDB_STUDY_TYPE)
			db_studies_count = len(paginate_query_results(db_studies, offset, limit)) if (limit or offset) \
				else db_studies.count()
			logger.warning('Begin bulk index of DICOM study data: queue-size="%s"' % db_studies_count)

			for r_db in (paginate_query_results(db_studies, offset, limit) if (limit or offset) else db_studies):

				# Index study, increment batch counter
				sp, s = cache_index_study(sonador_manager, session, r_db.publicid, commit=False, **kwargs)
				opcount += 1

				# Commit records to database at end of batch
				if opcount % batch_size == 0:
					session.commit()
					logger.warning('Bulk DICOM study data committed to resource cache: progress=%s/%s' % (opcount, db_studies_count))

				logger.debug('Import of study (uid=%s) to cache successful: patient="%s" series-count="%s"' 
					% (s.pk, s.patient, len(s.series_collection)))

			session.commit()
			session.flush()

		return OpResults(True, opcount, None)

	except Exception as err:
		logger.error('Unable to complete indexing of study records. Error:\n%s' % err)
		return OpResults(False, opcount, err)


def cache_syncdb_index_studies(sonador_manager: SonadorServerManager, sessionmaker, db_studies=None, cache_study_ghosts=None, 
		batch_size=100, limit=1000, offset=0, **kwargs):
	'''	Synchronize Orthanc's resource database with the Sonador Resource cache.

		1. Study records present in the Resources, but not in CacheStudy table are propagated to the cache.
		2. Study records present in CacheStudy, but no longer in Resources are pruned.
	'''
	with sessionmaker() as session:

		# Determine missing studies and ghosted studies
		db_studies = db_studies or cache_index_missing_resources(session, CacheStudy)
		cache_study_ghosts = cache_study_ghosts or cache_index_ghosts(session, CacheStudy)

		logger.warning('Synchronize DICOM study resources to Sonador resource cache: missing-studies="%s" ghosted-studies="%s"' % (
			db_studies.count(), cache_study_ghosts.count(),
		))

		# Bulk index patients
		if db_studies.count():
			cache_bulk_index_studies(sonador_manager, sessionmaker, db_studies=db_studies,
				batch_size=batch_size, limit=limit, offset=offset, **kwargs)

		# Remove ghosted patient records (records present in cache, but no longer on the server)
		for g in cache_study_ghosts.all():
			remove_cache_resource(sonador_manager, sessionmaker, CacheStudy, g.uid)


def cache_index_series(sonador_manager: SonadorServerManager, session, uid, commit=True, link=True, **kwargs):
	'''	Add a series to the Sonador cache

		@returns tuple: CacheSeries, ImagingSeries
	'''
	sx = orthancserver_get_series(sonador_manager, uid)
	return CacheSeries.index(session, sx, commit=commit, link=link, **kwargs), sx


def cache_bulk_index_series(sonador_manager: SonadorServerManager, sessionmaker, db_series=None, batch_size=100, limit=None, offset=None,
		**kwargs):
	'''	Bulk import of DICOM series objects into the Sonador Resource Cache
	'''
	opcount = 0
	
	try:	

		with sessionmaker() as session:
			db_series = db_series or session.query(Resource).filter_by(resourcetype=ORTHANCDB_SERIES_TYPE)
			db_series_count = len(paginate_query_results(db_series, offset, limit)) if (limit or offset) \
				else db_series.count()
			
			logger.warning('Begin bulk index of DICOM series data: queue-size="%s"' % db_series_count)

			for r_db in (paginate_query_results(db_series, offset, limit) if (limit or offset) else db_series):

				# Index series, increment batch counter
				cs, sx = cache_index_series(sonador_manager, session, r_db.publicid, commit=False, **kwargs)
				opcount += 1

				# Commit records to database at end of batch
				if opcount % batch_size == 0:
					session.commit()
					logger.warning('Bulk DICOM series data committed to resource cache: progress=%s/%s' % (opcount, db_series_count))

				logger.debug('Import of series (uid=%s) to cache successful: study="%s" modality="%s"'
					% (sx.pk, sx.study, sx.modality))

			session.commit()
			session.flush()

		return OpResults(True, opcount, None)

	except Exception as err:
		logger.error('Unable to complete indexing of the series records. Error:\n%s' % err)
		return OpResults(False, opcount, err)


def cache_syncdb_index_series(sonador_manager: SonadorServerManager, sessionmaker, db_series=None, cache_series_ghosts=None, 
		batch_size=100, limit=1000, offset=0, **kwargs):
	'''	Synchronize Orthanc's resource database with the Sonador Resource cache.

		1. Series records present in the Resources, but not in CacheSeries table are propagated to the cache.
		2. Series records present in CacheSeries, but no longer in Resources are pruned.
	'''
	with sessionmaker() as session:

		# Determine missing studies and ghosted studies
		db_series = db_series or cache_index_missing_resources(session, CacheSeries)
		cache_series_ghosts = cache_series_ghosts or cache_index_ghosts(session, CacheSeries)

		logger.warning('Synchronize DICOM series resources to Sonador resource cache: missing-series="%s" ghosted-series="%s"' % (
			db_series.count(), cache_series_ghosts.count(),
		))

		# Bulk index patients
		if db_series.count():
			cache_bulk_index_series(sonador_manager, sessionmaker, db_series=db_series,
				batch_size=batch_size, limit=limit, offset=offset, **kwargs)

		# Remove ghosted patient records (records present in cache, but no longer on the server)
		for g in cache_series_ghosts.all():
			remove_cache_resource(sonador_manager, sessionmaker, CacheSeries, g.uid)


def cache_index_instance(sonador_manager: SonadorServerManager, session, uid, commit=True, link=True, **kwargs):
	'''	Import a DICOM instance into the Sonador resource cache
	'''
	dcm = orthancserver_get_instance(sonador_manager, uid)
	return CacheInstance.index(session, dcm, commit=commit, link=link, **kwargs), dcm


def cache_bulk_index_instances(sonador_manager: SonadorServerManager, sessionmaker, db_instances=None, batch_size=100, limit=None, offset=None,
		**kwargs):
	'''	Bulk import of DICOM instances into the Sonador Resource Cache
	'''
	opcount = 0

	try:
		
		with sessionmaker() as session:
			db_instances = db_instances or session.query(Resource).filter_by(resourcetype=ORTHANCDB_INSTANCE_TYPE)
			db_instance_count = len(paginate_query_results(db_instances, offset, limit)) if (limit or offset) \
				else db_instances.count()
			
			logger.warning('Begin bulk index of DICOM instance data: queue-size="%s"' % db_instance_count)

			for r_db in (paginate_query_results(db_instances, offset, limit) if (limit or offset) else db_instances):

				# Index instances, increment batch counter
				cs, dcm = cache_index_instance(sonador_manager, session, r_db.publicid, commit=False, **kwargs)
				opcount += 1

				# Commit records to database at end of batch
				if opcount % batch_size == 0:
					
					# Commit data to the database and flush session
					session.commit()
					session.flush()
					
					logger.warning('Bulk DICOM instance data committed to resource cache: progreess="%s/%s' % (opcount, db_instance_count))

				logger.warning('Import of DICOM instance (uid=%s) to cache successful: series="%s"' % (dcm.pk, dcm.series))

			session.commit()
			session.flush()

		return OpResults(True, opcount, None)

	except Exception as err:
		logger.error('Unable to complete indexing of the series records. Error:\n%s' % err)
		return OpResults(False, opcount, err)


def cache_syncdb_index_instances(sonador_manager: SonadorServerManager, sessionmaker, db_instances=None, cache_instances_ghosts=None, 
		batch_size=100, limit=5000, offset=0, **kwargs):
	'''	Synchronize Orthanc's resource database with the Sonador Resource cache.

		1. Instance records present in the Resources, but not in CacheInstance table are propagated to the cache.
		2. Instance records present in CacheInstance, but no longer in Resources are pruned.
	'''
	with sessionmaker() as session:

		# Determine missing instances and ghosted resources
		db_instances = db_instances or cache_index_missing_resources(session, CacheInstance)
		cache_instances_ghosts = cache_instances_ghosts or cache_index_ghosts(session, CacheInstance)

		logger.warning('Synchronize DICOM instance resources to cache: missing-instances="%s" ghosted-instances="%s"' % (
			db_instances.count(), cache_instances_ghosts.count(),
		))

		# Bulk index instances
		if db_instances.count():
			cache_bulk_index_instances(sonador_manager, sessionmaker, db_instances=db_instances, 
				batch_size=batch_size, limit=limit, offset=offset, **kwargs)

		# Remove ghost records (records present in the cache, but no longer on the server)
		for g in cache_instances_ghosts.all():
			remove_cache_resource(sonador_manager, sessionmaker, CacheInstance, g.uid)


def cache_level_tags(resource_type, dcm_privatetags=None, dcm_datetags=None):
	'''	Private-tag list and date/time tags configured for one resource level, selected the way
		the internal index endpoint selects them.

		@input resource_type (str): level type, e.g. CacheStudy.type
		@input dcm_privatetags (dict): configured private tags, keyed by level type
		@input dcm_datetags (dict): configured date/time tags (the "Tags" mapping)

		@returns tuple: private-tag names (or None), date/time tag keys for the level
	'''
	return (dcm_privatetags or {}).get(resource_type), \
		tuple(filter(lambda dmeta: dmeta.resource == resource_type, (dcm_datetags or {}).get('Tags', {}).values()))


def cache_apply_privatetags(session, cachemodel, ci, privatetags):
	'''	Bring the configured private-tag values in a main cache row into line with the level's
		private-tag row, which the index has just rewritten from the resource's DICOM instance.
		The main row's copy comes from the fetch, which merged the private-tag row as it stood
		before the index.

		@input cachemodel: cache model of the level, e.g. CacheStudy
		@input ci: main cache row returned by the index
		@input privatetags (list): private-tag names configured for the level
	'''
	if not privatetags:
		return

	pci = session.query(cachemodel.privatetags_resource_model).filter_by(uid=ci.uid).first()
	orthanc_data = { k: v for k, v in (ci.orthanc or {}).items() if k not in privatetags }
	orthanc_data.update(pci.orthanc if pci and pci.orthanc else {})
	ci.orthanc = orthanc_data


def cache_repair_level(session, cachemodel, uid, index_method, dcm_privatetags=None, dcm_datetags=None,
		preserve_mtime=False, on_step=None):
	'''	Index one cache row as part of a repair and flush it, so that the next level can link to it.

		@input cachemodel: cache model of the level
		@input uid (str): Orthanc ID of the resource
		@input index_method (callable): indexes the row without committing; called with the
			level's dcm_privatetags and dcm_datetags, returns the cache row
		@input preserve_mtime (bool): keep the mtime of a row which already exists
		@input on_step (callable): called with (cachemodel, uid) before the level is indexed

		@returns cache row
	'''
	if on_step:
		on_step(cachemodel, uid)

	privatetags, datetags = cache_level_tags(cachemodel.type, dcm_privatetags, dcm_datetags)
	existing = session.query(cachemodel.mtime).filter_by(uid=uid).first() if preserve_mtime else None

	ci = index_method(dcm_privatetags=privatetags, dcm_datetags=datetags)
	if existing is not None:
		ci.mtime = existing.mtime

	cache_apply_privatetags(session, cachemodel, ci, privatetags)
	session.flush()
	return ci


def cache_repair_study(sonador_manager: SonadorServerManager, session, study_uid, dcm_privatetags=None, dcm_datetags=None,
		preserve_study_mtime=False, on_step=None):
	'''	Re-index a study and its patient, linked, without committing. The patient row is flushed
		before the study is indexed and the study row before the function returns. The patient
		row keeps its mtime; the study row keeps its mtime when preserve_study_mtime is set.

		@input study_uid (str): Orthanc ID of the study
		@input on_step (callable): called with (cachemodel, uid) before each level is indexed

		@returns ImagingStudy: the study as fetched; its series attribute lists the Orthanc IDs
			of the study's series
	'''
	s = orthancserver_get_study(sonador_manager, study_uid)

	cache_repair_level(session, CachePatient, s.patient,
		lambda **kwargs: cache_index_patient(sonador_manager, session, s.patient, commit=False, **kwargs)[0],
		dcm_privatetags=dcm_privatetags, dcm_datetags=dcm_datetags, preserve_mtime=True, on_step=on_step)

	cache_repair_level(session, CacheStudy, s.pk,
		lambda **kwargs: CacheStudy.index(session, s, link=True, commit=False, **kwargs),
		dcm_privatetags=dcm_privatetags, dcm_datetags=dcm_datetags, preserve_mtime=preserve_study_mtime, on_step=on_step)

	return s


def cache_repair_series(sonador_manager: SonadorServerManager, session, series_uid, dcm_privatetags=None, dcm_datetags=None,
		preserve_mtime=False, on_step=None):
	'''	Re-index one series, linked, without committing. The study's cache row must already be in
		the database. The series row keeps its mtime when preserve_mtime is set.

		@input series_uid (str): Orthanc ID of the series
		@input on_step (callable): called with (cachemodel, uid) before the series is indexed

		@returns ImagingSeries: the series as fetched
	'''
	if on_step:
		on_step(CacheSeries, series_uid)

	sx = orthancserver_get_series(sonador_manager, series_uid)
	cache_repair_level(session, CacheSeries, sx.pk,
		lambda **kwargs: CacheSeries.index(session, sx, link=True, commit=False, **kwargs),
		dcm_privatetags=dcm_privatetags, dcm_datetags=dcm_datetags, preserve_mtime=preserve_mtime)

	return sx


def cache_index_serverchange_callback(sonador_manager: SonadorServerManager, sessionmaker, cacheindex_method, **kwargs):
	'''	Create a server change callback that can be registered to an Orthanc event. 
		(Special attention needs to be paid to Index entries created using this method 
		as it is not possible to guarantee referential integrity at the time that the server change
		event executes. A suggested pattern is to create an initial index entry on a "new" signal
		and then link on a "stable" or "update" signal.)

		@input sonador_manager (orthanc_sonador.manager.SonadorServerManager): Sonador manager instance.
		@input sessionmaker (sqlalchemy.orm.session.sessionmaker): Sessionmaker instance to be used
			for database connections.
		@input cacheindex_method (callable): method that should be used in the server change
			event handler.

		@returns callable with signature:
			@input changeType: type of server event
			@input level: DICOM resource level
			@input resource: UID of the modified resource
	'''
	def serverchange_callback(changeType, level, resource):
		with sessionmaker() as session:
			logger.debug('DCM resource event (change-type=%s): level=%s resource=%s' % (changeType, level, resource))
			
			try: cacheindex_method(sonador_manager, session, resource, changeType=changeType, level=level, **kwargs)
			except Exception as err:
				logger.error('Unable to execute DCM resource callback: level=%s resource=%s. Error: "%s".\nTraceback:\n%s'
					% (level, resource, err, traceback.format_exc()))

	return serverchange_callback


def cache_index_logchange(sonador_manager: SonadorServerManager, session, resource, changeType=None, level=None, **kwargs):
	'''	Log changes within Orthanc. This method is used for debugging
	'''
	logger.warning('Orthanc resource event (change-type=%s): level=%s resource=%s. arguments="%s"' % (
		changeType, level, resource, kwargs
	))


def cache_related_row_deletes(cachemodel, resource):
	'''	Statements that remove the rows keyed to a cache resource by its UID: private tags, indexed
		date/time tags, comments, user and group ACL policies, and reviewer worklist items.

		These tables carry no foreign key to the cache tables, so neither the database cascade on
		`parent_id` nor a bulk delete of the cache row reaches them. The ORM cascades declared on the
		cache models cover exactly these tables, and no delete listeners are registered on them, so
		issuing the statements directly replaces `session.delete()` without losing any cleanup.
	'''
	statements = [
		sql_delete(cachemodel.privatetags_resource_model).where(cachemodel.privatetags_resource_model.uid == resource),
		sql_delete(cachemodel.datetime_resource_model).where(cachemodel.datetime_resource_model.uid == resource),
	]

	comment_model = getattr(cachemodel, 'comment_model', None)
	if comment_model is not None:
		statements.append(sql_delete(comment_model).where(
			getattr(comment_model, comment_model.resource_foreignkey_attr) == resource))

	for acl_model in (getattr(cachemodel, 'group_acl_model', None), getattr(cachemodel, 'user_acl_model', None)):
		if acl_model is not None:
			statements.append(sql_delete(acl_model).where(acl_model.resource == resource))

	worklist_model = getattr(cachemodel, 'worklist_reviewer_model', None)
	if worklist_model is not None:
		statements.append(sql_delete(worklist_model).where(worklist_model.resource == resource))

	return statements


# Cache model of the children of each level, linked by the child's `parent_id`
CACHE_CHILD_MODELS = { CachePatient: CacheStudy, CacheStudy: CacheSeries, CacheSeries: CacheInstance }


def cache_descendant_tag_deletes(cachemodel, resource):
	'''	Statements that remove the private-tag and timestamp rows of every descendant of a cache
		resource, found through the `parent_id` columns. They must run before the resource's row is
		removed, while the descendants' cache rows still exist.

		The `parent_id` cascade removes the descendants' cache rows but not these UID-keyed rows. They
		are otherwise removed only by each descendant's own removal, which the admin and ghost-sync
		paths never issue and a lost change notification skips. A timestamp row left behind survives a
		later re-index, which updates only the tags the new upload carries.

		Each level collects its UIDs into an array, and the next level and the tag rows are matched
		against that array, which lets PostgreSQL reach them through the `parent_id` index and the
		primary keys rather than joining against the whole tag table. The plan is still the planner's
		choice. The cast keeps `= ANY(...)` an array comparison: PostgreSQL reads
		`= ANY ((SELECT ...))` as a row-wise subquery.
	'''
	statements = []
	child_model, parents = CACHE_CHILD_MODELS.get(cachemodel), None

	while child_model is not None:
		in_scope = child_model.parent_id == resource if parents is None else child_model.parent_id == any_(parents)
		uids = cast(select(func.array_agg(child_model.uid)).where(in_scope).scalar_subquery(), ARRAY(String))

		for tag_model in (child_model.privatetags_resource_model, child_model.datetime_resource_model):
			statements.append(sql_delete(tag_model).where(tag_model.uid == any_(uids)))

		child_model, parents = CACHE_CHILD_MODELS.get(child_model), uids

	return statements


def remove_cache_resource(sonador_manager: SonadorServerManager, sessionmaker, cachemodel, resource, commit=True,
		log_previously_deleted=True, check_parents=True, **kwargs):
	'''	Remove a resource instance from the provided cache model

		The cache row and its related rows are removed with one statement per table in a single
		transaction. Cache rows of descendants are removed by the `parent_id` cascade in the database,
		and their private-tag and timestamp rows with them; their ACL, comment and worklist rows are
		removed when Orthanc signals the removal of each descendant. Every statement is idempotent:
		repeating a notification removes nothing further, provided no row with the same UID has been
		created in between. Rows are matched by UID only, so a notification that runs after the same
		resource has been uploaded or indexed again removes the new rows.

		@input sonador_manager (orthanc_sonador.manager.SonadorServerManager): Sonador manager instance
		@input sessionmaker (sqlalchemy.orm.session.sessionmaker): Sessionmaker instance
			to be used for database connections
		@input cachemodel: cachemodel type which should be used for removing the instance
	'''
	with sessionmaker() as session:

		try :

			# Raise an error if no cachemodel provided
			if cachemodel is None:
				raise Exception('Unable to remove Sonador resource=%s, invalid Resource cache model' % resource)

			# Descendants' tag rows first, while their cache rows exist: those go with the cascade below
			for statement in cache_descendant_tag_deletes(cachemodel, resource):
				session.execute(statement.execution_options(synchronize_session=False))

			# Studies and series remove a parent left without children: read the parent before the row goes
			parent_model = getattr(cachemodel, 'parent_resource_model', None) \
				if check_parents and cachemodel in (CacheStudy, CacheSeries) else None
			parent_id = None

			if parent_model is not None:
				cached = session.query(cachemodel.parent_id).filter(cachemodel.uid == resource).first()
				removed = cached is not None
				parent_id = cached.parent_id if cached else None

				if removed:
					session.execute(sql_delete(cachemodel).where(cachemodel.uid == resource)
						.execution_options(synchronize_session=False))

			else:
				removed = session.execute(sql_delete(cachemodel).where(cachemodel.uid == resource)
					.execution_options(synchronize_session=False)).rowcount > 0

			# Notify user that the resource was removed previously
			if not removed and log_previously_deleted:
				logger.warning('Unable to retrieve resource "%s" from cache table "%s", instance does not exist.'
					% (resource, cachemodel.__tablename__))

			# Related rows are removed whether or not the cache row was still present
			for statement in cache_related_row_deletes(cachemodel, resource):
				session.execute(statement.execution_options(synchronize_session=False))

			# Check for remaining siblings inside the same transaction, so that the session holds no
			# connection while the parent is removed below.
			remove_parent = bool(parent_id) and not session.query(
				sql_exists().where(cachemodel.parent_id == parent_id)).scalar()

			# Commit changes to database
			if commit:
				session.commit()

			# Remove a study or patient left without children. A parent left in the cache keeps its ACL
			# rows, and those rows re-attach when a resource with the same UID is uploaded again.
			if remove_parent:
				remove_cache_resource(sonador_manager, sessionmaker, parent_model, parent_id,
					check_parents=check_parents, log_previously_deleted=False)

		except Exception as err:
			logger.error('Unable to remove resource "%s" from cache table "%s". Error:\n%s\nTraceback: %s'
				% (resource, getattr(cachemodel, '__tablename__', None), err, traceback.format_exc()))


def remove_cache_serverchange_callback(sonador_manager: SonadorServerManager, sessionmaker, cachemodel, **kwargs):
	'''	Create a server change callback that can be registered to an Orthanc event for removing DICOM 
		resources from the server cache.

		@input sonador_manager (orthanc_sonador.manager.SonadorServerManager): Sonador manager instance.
		@input sessionmaker (sqlalchemy.orm.session.sessionmaker): Sessionmaker instance
			to be used for database connections.
		@input cachemodel: cachemodel type which should be used for removing the instance.

		@returns callable with signature:
			@input changeType: type of server event
			@input level: DICOM resource level
			@input resource: UID of the modified resource
	'''
	def serverchange_callback(changeType, level, resource, commit=True):
		'''	Server change callback method
		'''
		# Ensure that a valid cache model was provided
		if cachemodel is not None:

			logger.debug('remove DICOM resource (change-type=%s): level=%s resource=%s' % (changeType, level, resource))
			return remove_cache_resource(sonador_manager, sessionmaker, cachemodel, resource, commit=commit, **kwargs)

	return serverchange_callback


def remove_cache_level_serverchange_callback(sonador_manager: SonadorServerManager, sessionmaker, level_cachemodels, **kwargs):
	'''	Create a server change callback for Orthanc's "deleted" change, which is signalled once for
		each removed patient, study, series and instance. The cache model is selected from the level
		of the change, so that each removal is cleaned once, against its own table.

		@input level_cachemodels (dict): cache model keyed by Orthanc resource level
			(`orthanc.ResourceType`).

		@returns callable with signature:
			@input changeType: type of server event
			@input level: DICOM resource level
			@input resource: UID of the modified resource
	'''
	def serverchange_callback(changeType, level, resource, commit=True):
		'''	Server change callback method
		'''
		cachemodel = level_cachemodels.get(level)
		if cachemodel is None:
			logger.debug('remove DICOM resource (change-type=%s): no cache model for level=%s resource=%s'
				% (changeType, level, resource))
			return

		logger.debug('remove DICOM resource (change-type=%s): level=%s resource=%s' % (changeType, level, resource))
		return remove_cache_resource(sonador_manager, sessionmaker, cachemodel, resource, commit=commit, **kwargs)

	return serverchange_callback
