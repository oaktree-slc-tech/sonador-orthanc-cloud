'''	Connection settings for the Sonador CLI when it runs inside the Orthanc container.

	The CLI reads its connection from environment variables. A variable already set in the
	container is used as it is; a variable that is missing or empty is filled from the `Sonador`
	section of the Orthanc configuration.

	The setting names come from the `apisettings` modules of the Sonador client and Sonador
	Orthanc Common, which the probe loads from the system Python. It imports nothing from the
	CLI's virtual environment.
'''
import json, logging, os
from collections import OrderedDict

from sonador import apisettings as sonadorapi
from sonador_orthanc_common import apisettings as orthancapi_common

logger = logging.getLogger(__name__)


SONADOR_CLI_BINARY_DEFAULT = os.path.join(os.sep, 'usr', 'local', 'bin', 'sonador-cli')

# Environment variables read by the probe
ORTHANC_CONFIG_ENV = 'ORTHANC_CONFIG_LINUX'
SONADOR_CLI_BINARY_ENV = 'SONADOR_CLI_BINARY'


# Orthanc `Sonador` key -> CLI environment variable
ORTHANC2CLI_ENV_MAPPING = OrderedDict((
	(orthancapi_common.ORTHANC_SONADOR_CONFIG_URL, sonadorapi.SONADOR_URL),
	(orthancapi_common.ORTHANC_SONADOR_CONFIG_APITOKEN, sonadorapi.SONADOR_APITOKEN),
	(orthancapi_common.ORTHANC_SONADOR_CONFIG_ACCESSID, sonadorapi.SONADOR_ACCESS_ID),
	(orthancapi_common.ORTHANC_SONADOR_CONFIG_SECRET, sonadorapi.SONADOR_SECRET_KEY),
	(orthancapi_common.ORTHANC_SONADOR_CONFIG_VERIFYSSL, sonadorapi.SONADOR_VERIFY_SSL),
	(orthancapi_common.ORTHANC_SONADOR_CONFIG_INTERNALDNS, sonadorapi.SONADOR_INTERNAL_DNS),
	(orthancapi_common.ORTHANC_SERVER_ID, sonadorapi.SONADOR_IMAGING_SERVER),
))


def strip_json_comments(text):
	'''	Remove `//` and `/* */` comments, which Orthanc accepts in its configuration files and
		`json` does not. Text inside strings is left alone.
	'''
	out, i, n = [], 0, len(text)
	while i < n:
		c = text[i]
		if c == '"':
			j = i + 1
			while j < n and text[j] != '"':
				j += 2 if text[j] == '\\' else 1
			out.append(text[i:j + 1])
			i = j + 1
		elif text.startswith('//', i):
			while i < n and text[i] not in '\r\n':
				i += 1
		elif text.startswith('/*', i):
			end = text.find('*/', i + 2)
			i = n if end < 0 else end + 2
		else:
			out.append(c)
			i += 1
	return ''.join(out)


def _sonador_section(path):
	'''	The `Sonador` section of one configuration file, or None. A file that cannot be read or
		parsed is logged and skipped.
	'''
	try:
		with open(path) as f:
			data = json.loads(strip_json_comments(f.read()))
	except (OSError, UnicodeDecodeError, ValueError) as err:
		logger.warning('Skipping Orthanc configuration file "%s": %s' % (path, err))
		return None

	section = data.get(orthancapi_common.ORTHANC_CONFIG_SECTION_SONADOR) if isinstance(data, dict) else None
	return section if isinstance(section, dict) and section else None


def read_sonador_config(config_path):
	'''	The `Sonador` section of the Orthanc configuration at `config_path`.

		@input config_path (str): a configuration file, or a folder whose `*.json` files are
			read in name order; the first with a `Sonador` section is used.

		Returns an empty dict when no section is found.
	'''
	if os.path.isdir(config_path):
		paths = [os.path.join(config_path, f) for f in sorted(os.listdir(config_path)) if f.endswith('.json')]
	elif os.path.exists(config_path):
		paths = [config_path]
	else:
		logger.warning('Orthanc configuration "%s" does not exist' % config_path)
		paths = []

	for path in paths:
		if not os.path.isfile(path):
			continue
		section = _sonador_section(path)
		if section is not None:
			return section

	return {}


def _env_value(value):
	'''	A configuration value as an environment string; None for a value that is not set.
	'''
	if value is None:
		return None
	if isinstance(value, bool):
		return 'true' if value else 'false'
	value = str(value)
	return value if value.strip() else None


def cli_environment(sonador_config, environ=None, env_mappings=ORTHANC2CLI_ENV_MAPPING):
	'''	The environment for the CLI process.

		@input sonador_config (dict): the `Sonador` section of the Orthanc configuration
		@input environ (dict): the container environment; defaults to `os.environ`

		Each mapped variable that is set and not empty in `environ` is kept. Otherwise it is
		taken from `sonador_config` when the configuration has a value for it.
	'''
	env = dict(os.environ if environ is None else environ)
	for conf, var in env_mappings.items():
		if (env.get(var) or '').strip():
			continue
		value = _env_value(sonador_config.get(conf))
		if value is not None:
			env[var] = value
		else:
			env.pop(var, None)
	return env
