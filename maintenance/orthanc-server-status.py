#!/usr/bin/python3
'''	Server status probe: runs `sonador-cli pacs status` for this Orthanc server and exits with
	the CLI's exit code.

	Connection settings come from the container environment first, then from the `Sonador`
	section of the Orthanc configuration (ORTHANC_CONFIG_LINUX, a file or a folder; default
	/etc/orthanc). SONADOR_CLI_BINARY overrides the CLI path.
'''
import logging, os, subprocess, sys

from sonador_orthanc_common import apisettings as orthancapi_common

from cli import ORTHANC_CONFIG_ENV, SONADOR_CLI_BINARY_DEFAULT, SONADOR_CLI_BINARY_ENV, cli_environment, \
	read_sonador_config

logger = logging.getLogger('orthanc-server-status')


def main():
	logging.basicConfig(level=logging.INFO, format='%(name)s: %(message)s')

	config_path = os.environ.get(ORTHANC_CONFIG_ENV, orthancapi_common.ORTHANC_CONFIG_DEFAULT_LINUX)
	cli_binary = os.environ.get(SONADOR_CLI_BINARY_ENV, SONADOR_CLI_BINARY_DEFAULT)

	if not os.access(cli_binary, os.X_OK):
		logger.error('Sonador CLI is not available: %s' % cli_binary)
		return 1

	env = cli_environment(read_sonador_config(config_path))
	status = subprocess.run([cli_binary, 'pacs', 'status'], env=env, capture_output=True, text=True)

	if status.stdout: logger.info(status.stdout.rstrip())
	if status.stderr: logger.warning(status.stderr.rstrip())

	return status.returncode


if __name__ == '__main__':
	sys.exit(main())
