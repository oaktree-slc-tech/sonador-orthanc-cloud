'''	Configuration of deferred deletion: `Sonador.DeferredDelete` (keys of contract S-8 of
	oak-tree/medical-imaging/imaging-development-env#108).

	Everything is off by default. With no `Sonador.DeferredDelete` and no `Sonador.Storage` section,
	nothing of deferred deletion is started and the plugin behaves as the release before it.
'''
CONF_SECTION = 'DeferredDelete'

WORKER_INPROCESS = 'inprocess'
WORKER_NONE = 'none'

DEFAULTS = {
	'Enable': False,
	'Worker': WORKER_INPROCESS,
	'StepBudgetMs': 2000,
	'ThrottleMs': 1000,
	'MaxRunningJobs': 1,
	'MaxOpenJobs': 100,
	'MaxJobAgeSeconds': 7 * 86400,
	'OwnershipSeconds': 60,
	'BarrierRefreshSeconds': 10,
	'BarrierMaxAgeSeconds': 30,
	'MaxPendingObjects': 1000000,
	'MaxStepInstances': 50,
	'PurgeGraceSeconds': 900,
	'StorageMaxAttempts': 10,
}

INTEGER_KEYS = tuple(k for k in DEFAULTS if k not in ('Enable', 'Worker'))


class DeferredSettings:
	def __init__(self, conf_sonador):
		section = (conf_sonador or {}).get(CONF_SECTION)
		self.configured = isinstance(section, dict) or isinstance((conf_sonador or {}).get('Storage'), dict)
		values = dict(DEFAULTS)
		if isinstance(section, dict):
			unknown = set(section) - set(DEFAULTS)
			if unknown:
				raise ValueError('Unknown keys in Sonador.%s: %s' % (CONF_SECTION, ', '.join(sorted(unknown))))
			values.update(section)
		for k in INTEGER_KEYS:
			values[k] = int(values[k])
			if values[k] < 0:
				raise ValueError('Sonador.%s.%s must not be negative' % (CONF_SECTION, k))
		if values['Worker'] not in (WORKER_INPROCESS, WORKER_NONE):
			raise ValueError('Sonador.%s.Worker must be "%s" or "%s"' % (CONF_SECTION, WORKER_INPROCESS, WORKER_NONE))
		values['Enable'] = bool(values['Enable'])
		if values['MaxStepInstances'] < 1:
			values['MaxStepInstances'] = 1
		self.values = values

	def __getattr__(self, name):
		try:
			return self.__dict__['values'][name]
		except KeyError:
			raise AttributeError(name)

	@property
	def runs_worker(self):
		return self.values['Worker'] == WORKER_INPROCESS
