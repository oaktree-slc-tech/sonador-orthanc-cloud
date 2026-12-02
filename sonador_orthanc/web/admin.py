'''	The second layer of the access rule for administrative routes (contract S-11 of
	oak-tree/medical-imaging/imaging-development-env#108).

	The rule itself is enforced by Sonador's authorization decision, which `orthanc-authorization`
	asks about each request (oak-tree/medical-imaging/sonador#87). Each view also loads the user
	context and refuses a caller whose identity cannot be established, or who is not a superuser.
	This layer does not know about attachment to the imaging server.

	S-11 also names the Sonador web application. Its credential is recognized here once Sonador's
	introspection endpoint resolves a verified server credential to its internal identity, which is
	part of oak-tree/medical-imaging/sonador#87; until then the web application is refused by this layer.
'''
import json, logging

from .secure_user import UserContextMixin

logger = logging.getLogger(__name__)

REASON_FORBIDDEN = 'forbidden'


def refusal(message, reason, **extra):
	'''	The body of a refusal: a JSON object with `Message` and `Reason` (S-8)
	'''
	body = {'Message': message, 'Reason': reason}
	body.update(extra)
	return body


class AdministratorRouteMixin(UserContextMixin):
	'''	Mixin for the views of administrative routes. Call `refuse_unless_administrator()` first;
		it sends the refusal and returns True when the caller may not proceed.
	'''
	def caller_is_administrator(self, request):
		try:
			self.init_user_context(request)
		except Exception as err:
			logger.info('Administrative route refused: identity not established (%s)' % type(err).__name__)
			return False
		return bool(getattr(self.user, 'is_superuser', False))

	def requester(self):
		user = getattr(self, 'user', None)
		if user is None:
			return None
		data = getattr(user, '_objectdata', {}) or {}
		return {'Username': data.get('username'), 'ID': data.get('pk') or data.get('id')}

	def refuse_unless_administrator(self, request):
		if self.caller_is_administrator(request):
			return False
		self.send_response(json.dumps(refusal('This route answers administrators of the imaging server only.',
			REASON_FORBIDDEN)), status_code=403)
		return True
