'''	Hiding of a resource with an open deletion job (FR-7 of oak-tree/medical-imaging/orthanc-sonador#62).

	From acceptance, the resolvers answer as if the resource were absent. The job record decides,
	for the resource and its descendants; the check runs only where deferred deletion is configured,
	so that a deployment without it issues the same queries as before.
'''
from . import runtime as deferred_runtime


def configured():
	return deferred_runtime.CURRENT is not None


def hidden(session, publicid):
	'''	True when this resource, or one of its ancestors, has an open deletion job
	'''
	if not configured():
		return False
	from .jobs import excluded_job
	return excluded_job(session, publicid) is not None


def filter_visible(query, model):
	'''	List queries over the cache tables leave out rows whose projected state is set
	'''
	if not configured() or not hasattr(model, 'state'):
		return query
	return query.filter(model.state.is_(None))
