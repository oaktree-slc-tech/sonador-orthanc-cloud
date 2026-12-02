'''	Operator actions on a deletion job (oak-tree/medical-imaging/orthanc-sonador#62 FR-9, FR-10, FR-15;
	contracts S-1 and S-8). Each is one transaction that locks the job row and is conditional on the
	state it leaves, so that cancel, supersede and claim cannot interleave.
'''
from sqlalchemy import text

from ..db.deletion import DeletionJob, DeletionHold, JOB_ACCEPTED, JOB_REMOVING, JOB_PAUSED, JOB_CANCELLED, \
	JOB_CONFLICT, JOB_FAILURE_STATES, JOB_FAILED_PERMANENT, INDEX_LEFT, INDEX_REPLACED, OBJECT_LEFT, OBJECT_PENDING, \
	OBJECT_FAILED, LEVEL_INSTANCE
from .jobs import Refusal, unproject_hidden_state, lock_visibility, job_patient, REASON_NOT_CANCELLABLE, REASON_CONFLICT_CHANGED

REASON_INVALID_STATE = 'invalid-state'
REASON_INVALID_BODY = 'invalid-body'


def lock_job(session, job_id):
	job = session.query(DeletionJob).filter(DeletionJob.id == job_id).with_for_update().first()
	if job is None:
		raise Refusal(404, 'unknown-job', 'Deletion job %s does not exist' % job_id)
	return job


def cancel(session, job_id):
	'''	Only from `accepted`, and so before any step is prepared. The resource is visible again,
		except what an open job under it still hides.
	'''
	lock_visibility(session, [job_patient(session, job_id)])
	job = lock_job(session, job_id)
	if job.state != JOB_ACCEPTED:
		raise Refusal(409, REASON_NOT_CANCELLABLE, 'A job can be cancelled only while it is accepted; it is %s' % job.state,
			State=job.state)
	job.state = JOB_CANCELLED
	job.completion_at = text('now()')
	session.flush()
	unproject_hidden_state(session, job)
	return job


def pause(session, job_id):
	'''	`removing` to `paused`. A step in flight finishes: its second transaction is conditional on
		the generation, not on the state.
	'''
	job = lock_job(session, job_id)
	if job.state != JOB_REMOVING:
		raise Refusal(409, REASON_INVALID_STATE, 'Only a job in removing can be paused; it is %s' % job.state, State=job.state)
	job.state = JOB_PAUSED
	return job


def resume(session, job_id):
	job = lock_job(session, job_id)
	if job.state != JOB_PAUSED:
		raise Refusal(409, REASON_INVALID_STATE, 'Only a paused job can be resumed; it is %s' % job.state, State=job.state)
	job.state = JOB_REMOVING
	return job


INCLUDE_SQL = text('''
	INSERT INTO sonador_deletion_object (job_id, owner_internalid, owner_publicid, owner_level, attachment_uuid,
		attachment_type, index_state, object_state, attempts)
	SELECT :job, r.internalid, r.publicid, r.resourcetype, a.uuid, a.filetype,
		CASE WHEN a.filetype = 1 THEN 'pending' ELSE 'n/a' END, 'pending', 0
	FROM resources r JOIN attachedfiles a ON a.id = r.internalid
	WHERE r.publicid = ANY(:ids) AND r.resourcetype = 3
		AND NOT EXISTS (SELECT 1 FROM sonador_deletion_object x WHERE x.job_id = :job AND x.attachment_uuid = a.uuid)
''')


def retry(session, job_id, body=None):
	'''	From a failure state, the job returns to the state it left (`FailedFrom`). From `conflict`, the
		body names the conflict's revision and one resolution, which applies to every instance of it:
		`include` adds them to the scope as they are stored now, `leave` marks them left.
	'''
	job = lock_job(session, job_id)
	body = body or {}
	if job.state in JOB_FAILURE_STATES:
		if job.state == JOB_FAILED_PERMANENT:
			session.execute(text("UPDATE sonador_deletion_object SET attempts = 0, object_state = 'pending' "
				"WHERE job_id = :job AND object_state = 'failed'"), {'job': job.id})
		job.state = job.failed_from or JOB_REMOVING
		job.failed_from = None
		job.error = None
		job.reason = None
		job.retry_at = None
		job.overruns = 0
		job.step_size = 1
		return job

	if job.state != JOB_CONFLICT:
		raise Refusal(409, REASON_INVALID_STATE, 'Only a failed job or a job in conflict can be retried; it is %s' % job.state,
			State=job.state)
	if set(body) - {'Revision', 'Resolution'} or body.get('Resolution') not in ('include', 'leave') or not isinstance(body.get('Revision'), int):
		raise Refusal(400, REASON_INVALID_BODY, 'A retry of a conflict takes {"Revision": n, "Resolution": "include" or "leave"}')
	if body['Revision'] != job.conflict_revision:
		raise Refusal(409, REASON_CONFLICT_CHANGED, 'The conflict has changed', Conflict=job.conflict)

	instances = (job.conflict or {}).get('Instances', [])
	outside = [i['ID'] for i in instances if i.get('Kind') == 'outside-scope']
	replaced = [i['ID'] for i in instances if i.get('Kind') == 'replaced']
	if body['Resolution'] == 'include':
		if outside:
			session.execute(INCLUDE_SQL, {'job': job.id, 'ids': outside})
		if replaced:
			# The stored instance is not the one recorded: the old rows are left, and it is recorded as it is now
			session.execute(text("UPDATE sonador_deletion_object SET index_state = 'left', object_state = 'left' "
				"WHERE job_id = :job AND owner_publicid = ANY(:ids) AND owner_level = 3 AND index_state = 'replaced'"),
				{'job': job.id, 'ids': replaced})
			session.execute(INCLUDE_SQL, {'job': job.id, 'ids': replaced})
	else:
		if replaced:
			session.execute(text("UPDATE sonador_deletion_object SET index_state = 'left', object_state = 'left' "
				"WHERE job_id = :job AND owner_publicid = ANY(:ids) AND owner_level = 3"), {'job': job.id, 'ids': replaced})
		for publicid in outside:
			session.execute(text('''
				INSERT INTO sonador_deletion_object (job_id, owner_internalid, owner_publicid, owner_level, attachment_uuid,
					attachment_type, index_state, object_state, attempts)
				SELECT :job, r.internalid, r.publicid, 3, a.uuid, a.filetype, CASE WHEN a.filetype = 1 THEN 'left' ELSE 'n/a' END, 'left', 0
				FROM resources r JOIN attachedfiles a ON a.id = r.internalid WHERE r.publicid = :id AND r.resourcetype = 3'''),
				{'job': job.id, 'id': publicid})
	job.state = JOB_REMOVING
	job.conflict = None
	job.step_size = 1
	return job


def release_hold(session, job_id, body):
	'''	An operator releases a takeover hold after confirming the former process is gone (S-2)
	'''
	job = lock_job(session, job_id)
	epoch = (body or {}).get('Epoch')
	if not isinstance(epoch, str) or set(body) != {'Epoch'}:
		raise Refusal(400, REASON_INVALID_BODY, 'A release takes {"Epoch": "..."}')
	hold = session.query(DeletionHold).filter(DeletionHold.job_id == job.id, DeletionHold.epoch == epoch,
		DeletionHold.released_at.is_(None)).with_for_update().first()
	if hold is None:
		raise Refusal(404, 'unknown-hold', 'The job holds no unreleased hold with epoch %s' % epoch)
	hold.released_by = 'operator'
	hold.released_at = text('now()')
	return job


ACTIONS = {'cancel': cancel, 'pause': pause, 'resume': resume, 'retry': retry, 'release-hold': release_hold}
