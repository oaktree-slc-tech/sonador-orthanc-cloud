'''	Routes of deferred deletion (oak-tree/medical-imaging/orthanc-sonador#62 and #64; names and payloads
	of contract S-8, access of contract S-11):

	* `GET /sonador/deletions`, `GET /sonador/deletions/{id}`
	* `POST /sonador/deletions/{id}/cancel`, `/pause`, `/resume`, `/retry`, `/release-hold`
	* `GET /sonador/deletion-submissions/{id}`
	* `GET /sonador/deletions/guard`, `POST /sonador/deletions/guard/disable`
	* `POST /tools/bulk-delete`, registered only when deferred deletion is enabled
'''
import json, logging, posixpath, re

from sonador.serialization import SonadorJsonEncoder

from ..web.base import OrthancBaseView
from ..web.admin import AdministratorRouteMixin, refusal
from ..web.secure_user import UserContextMixin
from ..db.deletion import DeletionJob, LEVEL_INSTANCE, LEVEL_PATIENT, LEVEL_STUDY, LEVEL_SERIES
from . import jobs, actions, guard, runtime as deferred_runtime

logger = logging.getLogger(__name__)

UUID_RE = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'


def answer_refusal(view, err):
	headers = {'Retry-After': str(err.retry_after)} if err.retry_after else None
	return view.send_response(json.dumps(err.body(), cls=SonadorJsonEncoder), status_code=err.status, headers=headers)


class DeferredBaseView(AdministratorRouteMixin, OrthancBaseView):
	sonador_manager = None
	sessionmaker = None

	@property
	def runtime(self):
		return deferred_runtime.CURRENT

	def answer(self, body, status_code=None, headers=None):
		return self.send_response(json.dumps(body, cls=SonadorJsonEncoder), status_code=status_code, headers=headers)


class DeletionJobListView(DeferredBaseView):
	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		states = [s for s in (request.get('get', {}).get('state') or '').split(',') if s]
		limit = min(int(request.get('get', {}).get('limit') or 100), 1000)
		with self.sessionmaker() as session:
			q = session.query(DeletionJob)
			if states:
				q = q.filter(DeletionJob.state.in_(states))
			rows = q.order_by(DeletionJob.created_at.desc()).limit(limit).all()
			from .registry import live_processes
			processes = live_processes(session)
			body = [jobs.job_json(session, j, self.runtime, guard.verify, processes) for j in rows]
		return self.answer(body)


class DeletionJobView(DeferredBaseView):
	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		job_id = posixpath.basename(uri.rstrip('/'))
		with self.sessionmaker() as session:
			job = session.get(DeletionJob, job_id)
			if job is None:
				return self.answer(refusal('Deletion job %s does not exist' % job_id, 'unknown-job'), status_code=404)
			return self.answer(jobs.job_json(session, job, self.runtime, guard.verify))


class DeletionJobActionView(DeferredBaseView):
	action_regex = re.compile(r'^%s/(?P<id>%s)/(?P<action>cancel|pause|resume|retry|release-hold)/?$' % (jobs.JOBS_URL, UUID_RE))

	def post(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		m = self.action_regex.match(uri)
		try:
			body = json.loads(self.body) if self.body else {}
		except ValueError:
			return self.answer(refusal('The body is not JSON.', actions.REASON_INVALID_BODY), status_code=400)
		try:
			with self.sessionmaker() as session:
				job = actions.ACTIONS[m.group('action')](session, m.group('id'), body) \
					if m.group('action') in ('retry', 'release-hold') else actions.ACTIONS[m.group('action')](session, m.group('id'))
				session.commit()
				logger.warning('Deletion job %s: %s by %s' % (job.id, m.group('action'), (self.requester() or {}).get('Username')))
				if m.group('action') == 'cancel' and self.runtime is not None and self.runtime.barrier is not None:
					self.runtime.barrier.load()
				return self.answer(jobs.job_json(session, session.get(DeletionJob, m.group('id')), self.runtime, guard.verify))
		except jobs.Refusal as err:
			return answer_refusal(self, err)


class DeletionSubmissionView(DeferredBaseView):
	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		sid = posixpath.basename(uri.rstrip('/'))
		with self.sessionmaker() as session:
			body = jobs.submission_json(session, sid, self.runtime, guard.verify)
		if body is None:
			return self.answer(refusal('Submission %s does not exist' % sid, 'unknown-submission'), status_code=404)
		return self.answer(body)


class GuardStatusView(DeferredBaseView):
	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		with self.sessionmaker() as session:
			return self.answer(guard.status(session))


class GuardDisableView(DeferredBaseView):
	def post(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		with self.sessionmaker() as session:
			ok, reason = guard.disable(session)
			if not ok:
				session.rollback()
				return self.answer(refusal('The guard cannot be disabled: %s' % reason, 'guard-in-use'), status_code=409)
			session.commit()
			logger.warning('Deletion guard disabled by %s' % (self.requester() or {}).get('Username'))
			return self.answer(guard.status(session))


# Accepting deferred requests

def prefers_respond_async(headers):
	'''	`Prefer: respond-async` (RFC 7240): the header name matched without regard to case, and only
		the `respond-async` preference acted on
	'''
	for name, value in (headers or {}).items():
		if name.lower() != 'prefer':
			continue
		for pref in str(value).split(','):
			if pref.split(';')[0].split('=')[0].strip().lower() == 'respond-async':
				return True
	return False


def user_context(sonador_manager, request):
	'''	The user context of a request, for views that do not load one themselves
	'''
	ctx = type('UserContext', (UserContextMixin,), {'sonador_manager': sonador_manager})()
	ctx.init_user_context(request)
	return ctx


def requester_of(view, request):
	'''	The authenticated requester, for the job record
	'''
	try:
		ctx = user_context(view.sonador_manager, request)
		data = getattr(ctx.user, '_objectdata', {}) or {}
		return {'Username': data.get('username'), 'ID': data.get('pk') or data.get('id')}
	except Exception as err:
		logger.warning('Deferred deletion: the requester could not be identified (%s: %s)' % (type(err).__name__, err))
		return None


def accepted_response(view, results, submission_id, header_form):
	if submission_id:
		path = jobs.submission_path(submission_id)
		body = {'ID': submission_id, 'Path': path}
	else:
		job = results[0][1]
		path = jobs.job_path(job.id)
		body = {'ID': job.id, 'Path': path}
	headers = {'Location': path}
	if header_form:
		headers['Preference-Applied'] = 'respond-async'
	return view.send_response(json.dumps(body), status_code=202, headers=headers)


def accept_deferred(view, request, targets, priority=0, submission=False, header_form=False):
	rt = deferred_runtime.CURRENT
	try:
		with view.sessionmaker() as session:
			results, submission_id = jobs.accept(session, rt, targets, requester=requester_of(view, request),
				priority=priority, guard_check=guard.verify, submission=submission)
			session.commit()
			for _, job, created in results:
				if created and rt.barrier is not None:
					rt.barrier.add(job.resource)
			return accepted_response(view, results, submission_id, header_form)
	except jobs.Refusal as err:
		return answer_refusal(view, err)


def open_job_refusal(job):
	return jobs.Refusal(409, jobs.REASON_OPEN_JOB, 'The resource is being removed by deletion job %s' % job.id,
		ID=job.id, Path=jobs.job_path(job.id))


class BulkDeleteView(OrthancBaseView):
	'''	`POST /tools/bulk-delete` in front of the native route (AR-5 of oak-tree/medical-imaging/orthanc-sonador#62).
		A synchronous request that names a patient, study or series with an open job answers 409; instance
		identifiers are passed on without looking up their parents. A deferred request creates a submission.
	'''
	sonador_manager = None
	sessionmaker = None

	def post(self, output, uri, request, *args, **kwargs):
		import orthanc
		try:
			body = json.loads(self.body or b'{}')
		except ValueError:
			return self.send_response(json.dumps(refusal('The body is not JSON.', 'invalid-body')), status_code=400)
		resources = body.get('Resources') if isinstance(body, dict) else None
		if not isinstance(resources, list) or not all(isinstance(r, str) for r in resources):
			return self.send_response(json.dumps(refusal('Resources must be a list of identifiers.', 'invalid-body')), status_code=400)
		asynchronous, synchronous = body.get('Asynchronous'), body.get('Synchronous')
		if asynchronous is not None and synchronous is not None and bool(asynchronous) == bool(synchronous):
			return self.send_response(json.dumps(refusal('Asynchronous and Synchronous contradict each other.', 'invalid-body')), status_code=400)
		deferred = bool(asynchronous) or (synchronous is not None and not synchronous)

		if deferred:
			return self.deferred(request, resources, body.get('Priority', 0))

		with self.sessionmaker() as session:
			for rid in resources:
				h, job = jobs.resolve(session, rid)
				if h is not None and h.level == LEVEL_INSTANCE:
					continue
				if job is not None:
					return answer_refusal(self, open_job_refusal(job))
		# The built-in route, beneath this wrapper
		native = orthanc.RestApiPost('/tools/bulk-delete', self.body or b'{}')
		return self.send_response(native if native else '', mtype='application/json')

	def deferred(self, request, resources, priority):
		if not isinstance(priority, int) or isinstance(priority, bool):
			return self.send_response(json.dumps(refusal('Priority must be an integer.', 'invalid-body')), status_code=400)
		# Each identifier is authorized as a synchronous removal would be: the caller holds the
		# remove permission on this server, or is a superuser
		ctx = None
		try:
			ctx = user_context(self.sonador_manager, request)
			allowed = getattr(ctx.user, 'is_superuser', False) or 'remove' in (getattr(ctx.user, 'permissions', None) or [])
		except Exception:
			allowed = False
		if not allowed:
			return answer_refusal(self, jobs.Refusal(403, jobs.REASON_FORBIDDEN, 'Forbidden resources', Resources=list(resources)))
		self.user = getattr(ctx, 'user', None)
		return accept_deferred(self, request, list(resources), priority=priority, submission=True)


def init_deletion_endpoints(sonador_manager, sessionmaker, enabled):
	import orthanc
	kw = {'sonador_manager': sonador_manager, 'sessionmaker': sessionmaker}
	orthanc.RegisterRestCallback(jobs.JOBS_URL, DeletionJobListView.as_view(**kw))
	orthanc.RegisterRestCallback(jobs.JOBS_URL + '/guard', GuardStatusView.as_view(**kw))
	orthanc.RegisterRestCallback(jobs.JOBS_URL + '/guard/disable', GuardDisableView.as_view(**kw))
	orthanc.RegisterRestCallback(jobs.JOBS_URL + '/' + UUID_RE, DeletionJobView.as_view(**kw))
	orthanc.RegisterRestCallback(jobs.JOBS_URL + '/' + UUID_RE + '/(cancel|pause|resume|retry|release-hold)', DeletionJobActionView.as_view(**kw))
	orthanc.RegisterRestCallback(jobs.SUBMISSIONS_URL + '/' + UUID_RE, DeletionSubmissionView.as_view(**kw))
	if enabled:
		orthanc.RegisterRestCallback('/tools/bulk-delete', BulkDeleteView.as_view(**kw))
