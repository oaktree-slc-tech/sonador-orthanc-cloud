'''	Unit tests for the server status probe (`maintenance/orthanc-server-status.py`) and its
	connection settings (`maintenance/cli`).

	Run with:  python3 -m pytest tests
'''
import importlib.util, json, os, stat, subprocess, sys

import pytest

TESTS = os.path.dirname(os.path.abspath(__file__))
MAINTENANCE = os.path.join(os.path.dirname(TESTS), 'maintenance')
PROBE = os.path.join(MAINTENANCE, 'orthanc-server-status.py')

_spec = importlib.util.spec_from_file_location('maintenance_cli', os.path.join(MAINTENANCE, 'cli', '__init__.py'))
probecli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probecli)

# The setting names, from the same `apisettings` modules the probe uses
sonadorapi, orthancapi_common = probecli.sonadorapi, probecli.orthancapi_common
SECTION = orthancapi_common.ORTHANC_CONFIG_SECTION_SONADOR
CONF_URL = orthancapi_common.ORTHANC_SONADOR_CONFIG_URL
CONF_APITOKEN = orthancapi_common.ORTHANC_SONADOR_CONFIG_APITOKEN
CONF_SERVER_ID = orthancapi_common.ORTHANC_SERVER_ID

CONFIG = {
	CONF_URL: 'http://config:8070',
	CONF_APITOKEN: 'config-token',
	orthancapi_common.ORTHANC_SONADOR_CONFIG_ACCESSID: 'config-id',
	orthancapi_common.ORTHANC_SONADOR_CONFIG_SECRET: 'config-secret',
	orthancapi_common.ORTHANC_SONADOR_CONFIG_VERIFYSSL: True,
	orthancapi_common.ORTHANC_SONADOR_CONFIG_INTERNALDNS: False,
	CONF_SERVER_ID: 'config-server',
}


def write(path, text):
	with open(path, 'w') as f:
		f.write(text)
	return path


# Precedence

def test_config_fills_unset_variables():
	env = probecli.cli_environment(CONFIG, environ={'PATH': '/usr/bin'})
	assert env[sonadorapi.SONADOR_URL] == 'http://config:8070'
	assert env[sonadorapi.SONADOR_APITOKEN] == 'config-token'
	assert env[sonadorapi.SONADOR_ACCESS_ID] == 'config-id'
	assert env[sonadorapi.SONADOR_SECRET_KEY] == 'config-secret'
	assert env[sonadorapi.SONADOR_VERIFY_SSL] == 'true'
	assert env[sonadorapi.SONADOR_INTERNAL_DNS] == 'false'
	assert env[sonadorapi.SONADOR_IMAGING_SERVER] == 'config-server'
	assert env['PATH'] == '/usr/bin'


@pytest.mark.parametrize('var, conf', [(v, c) for c, v in probecli.ORTHANC2CLI_ENV_MAPPING.items()])
def test_container_variable_wins(var, conf):
	env = probecli.cli_environment(CONFIG, environ={var: 'from-container'})
	assert env[var] == 'from-container'


@pytest.mark.parametrize('value', ['', '   '])
def test_empty_container_variable_falls_back_to_config(value):
	env = probecli.cli_environment(CONFIG, environ={sonadorapi.SONADOR_URL: value})
	assert env[sonadorapi.SONADOR_URL] == 'http://config:8070'


def test_blank_variable_without_config_value_is_removed():
	env = probecli.cli_environment({}, environ={sonadorapi.SONADOR_APITOKEN: ' ', 'OTHER': 'x'})
	assert sonadorapi.SONADOR_APITOKEN not in env
	assert env['OTHER'] == 'x'


def test_empty_config_values_are_not_set():
	env = probecli.cli_environment({CONF_URL: '', CONF_APITOKEN: None}, environ={})
	assert sonadorapi.SONADOR_URL not in env and sonadorapi.SONADOR_APITOKEN not in env


def test_process_environment_is_not_modified(monkeypatch):
	monkeypatch.delenv(sonadorapi.SONADOR_URL, raising=False)
	probecli.cli_environment(CONFIG)
	assert sonadorapi.SONADOR_URL not in os.environ


# Reading the configuration

def test_folder_skips_non_json_and_reads_in_name_order(tmp_path):
	write(tmp_path / 'ohif.js', 'window.config = {};')
	write(tmp_path / 'a-plugins.json', json.dumps({'Plugins': []}))
	write(tmp_path / 'b-orthanc.json', json.dumps({SECTION: {CONF_URL: 'http://b'}}))
	write(tmp_path / 'c-other.json', json.dumps({SECTION: {CONF_URL: 'http://c'}}))
	assert probecli.read_sonador_config(str(tmp_path)) == {CONF_URL: 'http://b'}


def test_invalid_json_file_is_skipped(tmp_path, caplog):
	write(tmp_path / 'a.json', '{ not json')
	write(tmp_path / 'b.json', json.dumps({SECTION: {CONF_APITOKEN: 't'}}))
	assert probecli.read_sonador_config(str(tmp_path)) == {CONF_APITOKEN: 't'}
	assert 'a.json' in caplog.text


def test_single_file_path(tmp_path):
	path = write(tmp_path / 'orthanc.json', json.dumps({SECTION: {CONF_SERVER_ID: 'dev01'}}))
	assert probecli.read_sonador_config(str(path)) == {CONF_SERVER_ID: 'dev01'}


def test_missing_path_gives_empty_config(tmp_path):
	assert probecli.read_sonador_config(str(tmp_path / 'absent')) == {}


def test_orthanc_comments_are_accepted(tmp_path):
	text = '''{
		// Sonador connection
		"%s": { /* inline */ "%s": "http://host//path", "%s": "a/*b*/c" }
	}''' % (SECTION, CONF_URL, CONF_APITOKEN)
	path = write(tmp_path / 'orthanc.json', text)
	assert probecli.read_sonador_config(str(path)) == {CONF_URL: 'http://host//path', CONF_APITOKEN: 'a/*b*/c'}


def test_escaped_quote_in_string():
	assert json.loads(probecli.strip_json_comments('{"a": "x\\"// y"} // z')) == {'a': 'x"// y'}


# The probe script

FAKE_CLI = '''#!/bin/sh
printf '%s\\n' "$*" > "$PROBE_OUT"
env | sort >> "$PROBE_OUT"
echo "Status for server: Connected" >&2
exit ${FAKE_EXIT:-0}
'''


def probe_environment(tmp_path, **extra_env):
	'''	The environment for running the probe script. Its interpreter loads the same stubs as this
		suite (tests/conftest.py), so that both resolve the `apisettings` names alike.
	'''
	sitedir = tmp_path / 'site'
	sitedir.mkdir()
	write(sitedir / 'sitecustomize.py', 'import sys\nsys.path.insert(0, %r)\nimport conftest\n' % TESTS)
	env = {k: v for k, v in os.environ.items() if k not in probecli.ORTHANC2CLI_ENV_MAPPING.values()}
	env['PYTHONPATH'] = str(sitedir)
	env.update(extra_env)
	return env


def run_probe(tmp_path, extra_env, cwd):
	cli = write(tmp_path / 'sonador-cli', FAKE_CLI)
	os.chmod(cli, os.stat(cli).st_mode | stat.S_IXUSR)
	confdir = tmp_path / 'etc'
	confdir.mkdir()
	write(confdir / 'orthanc.json', json.dumps({SECTION: CONFIG}))
	env = probe_environment(tmp_path, **{probecli.SONADOR_CLI_BINARY_ENV: str(cli),
		probecli.ORTHANC_CONFIG_ENV: str(confdir), 'PROBE_OUT': str(tmp_path / 'out.txt')}, **extra_env)
	result = subprocess.run([sys.executable, PROBE], env=env, cwd=cwd, capture_output=True, text=True)
	out = (tmp_path / 'out.txt').read_text() if (tmp_path / 'out.txt').exists() else ''
	return result, out


def test_probe_runs_pacs_status_with_merged_environment(tmp_path):
	result, out = run_probe(tmp_path, {sonadorapi.SONADOR_URL: 'http://container:8070'}, cwd='/')
	assert result.returncode == 0, result.stderr
	lines = out.splitlines()
	assert lines[0] == 'pacs status'
	assert '%s=http://container:8070' % sonadorapi.SONADOR_URL in lines
	assert '%s=config-token' % sonadorapi.SONADOR_APITOKEN in lines
	assert '%s=config-server' % sonadorapi.SONADOR_IMAGING_SERVER in lines


def test_probe_returns_cli_exit_code_from_any_directory(tmp_path):
	result, _ = run_probe(tmp_path, {'FAKE_EXIT': '3'}, cwd=str(tmp_path))
	assert result.returncode == 3


def test_probe_fails_when_cli_is_missing(tmp_path):
	env = probe_environment(tmp_path, **{probecli.SONADOR_CLI_BINARY_ENV: str(tmp_path / 'absent')})
	result = subprocess.run([sys.executable, PROBE], env=env, capture_output=True, text=True)
	assert result.returncode == 1
	assert 'not available' in result.stderr
