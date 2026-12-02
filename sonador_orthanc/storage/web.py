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
