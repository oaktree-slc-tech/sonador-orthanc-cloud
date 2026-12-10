'''	`GET /sonador/storage`: the storage provider of this process, and of every process with a
	current heartbeat (FR-9 of oak-tree/medical-imaging/orthanc-sonador#67; fields of contract S-8).
'''
import json, logging

from sonador.serialization import SonadorJsonEncoder

from ..web.base import OrthancBaseView
from ..web.admin import AdministratorRouteMixin

logger = logging.getLogger(__name__)


class StorageStatusView(AdministratorRouteMixin, OrthancBaseView):
	sonador_manager = None
	sessionmaker = None
	storage_service = None

	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		with self.sessionmaker() as session:
			status = self.storage_service.status(session)
			session.commit()
		return self.send_response(json.dumps(status, cls=SonadorJsonEncoder))


# Reconciliation (oak-tree/medical-imaging/orthanc-sonador#68; routes and payloads of contract S-8)

import re

from ..deferred.jobs import Refusal
from ..deferred import runtime as deferred_runtime
from ..db.reconcile import ReconcileRun
from ..web.admin import refusal
from . import reconcile

RUN_ID_RE = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'


class ReconcileBaseView(AdministratorRouteMixin, OrthancBaseView):
	sonador_manager = None
	sessionmaker = None

	@property
	def runtime(self):
		return deferred_runtime.CURRENT

	def answer(self, body, status_code=None):
		return self.send_response(json.dumps(body, cls=SonadorJsonEncoder), status_code=status_code)

	def refuse(self, err):
		return self.answer(err.body(), status_code=err.status)

	def json_body(self):
		if not self.body:
			return {}
		try:
			return json.loads(self.body)
		except ValueError:
			raise Refusal(400, reconcile.REASON_INVALID_BODY, 'The body is not JSON.')

	def accepted(self, run_id):
		return self.answer({'ID': run_id, 'Path': reconcile.run_path(run_id)}, status_code=202)


class ReconcileStartView(ReconcileBaseView):
	'''	`POST /sonador/storage/reconcile`
	'''
	def post(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		try:
			body = self.json_body()
			with self.sessionmaker() as session:
				run_id = reconcile.start(session, self.runtime, body, requester=self.requester()).id
				session.commit()
		except Refusal as err:
			return self.refuse(err)
		logger.warning('Reconciliation run %s started by %s' % (run_id, (self.requester() or {}).get('Username')))
		return self.accepted(run_id)


class ReconcileRunView(ReconcileBaseView):
	'''	`GET /sonador/storage/reconcile/{id}`, with `list`, `since` and `limit` for a page of a list
	'''
	def get(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		run_id = uri.rstrip('/').rsplit('/', 1)[-1]
		params = request.get('get', {}) or {}
		with self.sessionmaker() as session:
			run = session.get(ReconcileRun, run_id)
			if run is None:
				return self.answer(refusal('Reconciliation run %s does not exist.' % run_id, reconcile.REASON_UNKNOWN_RUN), status_code=404)
			try:
				if params.get('list'):
					return self.answer(reconcile.list_json(session, run, params.get('list'), params.get('since'), params.get('limit')))
				return self.answer(reconcile.run_json(session, run))
			except Refusal as err:
				return self.refuse(err)


class ReconcileActionView(ReconcileBaseView):
	'''	`POST /sonador/storage/reconcile/{id}/remove` and `/resume`
	'''
	action_regex = re.compile(r'^%s/(?P<id>%s)/(?P<action>remove|resume)/?$' % (reconcile.RECONCILE_URL, RUN_ID_RE))

	def post(self, output, uri, request, *args, **kwargs):
		if self.refuse_unless_administrator(request):
			return
		m = self.action_regex.match(uri)
		who = (self.requester() or {}).get('Username')
		try:
			with self.sessionmaker() as session:
				if m.group('action') == 'remove':
					run = reconcile.request_removal(session, self.runtime, m.group('id'), self.json_body(), requester=self.requester())
					run_id, age = run.id, run.removal_minimum_age_seconds
					session.commit()
					logger.warning('Reconciliation run %s: removal requested by %s (minimum age %s s)' % (run_id, who, age))
					return self.accepted(run_id)
				run = reconcile.resume(session, self.runtime, m.group('id'))
				session.commit()
				logger.warning('Reconciliation run %s: resume requested by %s; state %s' % (run.id, who, run.state))
				return self.answer(reconcile.run_json(session, run))
		except Refusal as err:
			return self.refuse(err)


def init_reconcile_endpoints(sonador_manager, sessionmaker):
	import orthanc
	kw = {'sonador_manager': sonador_manager, 'sessionmaker': sessionmaker}
	orthanc.RegisterRestCallback(reconcile.RECONCILE_URL, ReconcileStartView.as_view(**kw))
	orthanc.RegisterRestCallback(reconcile.RECONCILE_URL + '/' + RUN_ID_RE, ReconcileRunView.as_view(**kw))
	orthanc.RegisterRestCallback(reconcile.RECONCILE_URL + '/' + RUN_ID_RE + '/(remove|resume)', ReconcileActionView.as_view(**kw))
