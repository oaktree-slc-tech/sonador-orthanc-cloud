# Sonador Orthanc Plugin
[Sonador](https://sonador.oak-tree.tech) is an open source platform for medical imaging visualization and research.
Sonador helps researchers and developers solve clinical and scientific challenges by providing 
tools to create real-time, secure, and scalable solutions. A Sonador Deployment is composed of two components:
* a web application, which manages users, groups and access rights,
* and one or more imaging servers, which store the DICOM data

 Each imaging server is an [Orthanc](https://www.orthanc-server.com/) PACS instance.

This repository holds the plugin that makes an Orthanc server a Sonador imaging server. It is a
Python program that Orthanc loads through its [Python plugin](https://orthanc.uclouvain.be/book/plugins/python.html) 
and runs inside the Orthanc process. It adds the following to Orthanc:

| Capability | What the plugin does |
| --- | --- |
| Registration | Records the server in the web application at startup, and applies the DICOM modalities and DICOMweb remotes configured there |
| Resource cache | Keeps tables of patients, studies, series and instances in the index database. Queries, the DICOMweb study list and C-FIND are answered from them |
| Access control | Stores access lists for users and groups on patients, studies and series, and limits query results to what the caller may see |
| Review data | Stores comments on studies and series, worklists that assign studies to reviewers, Series Tags (coded labels on a series) and the DICOM attributes a group chooses to display |

Kafka export, deferred deletion, storage reconciliation and browser sessions for Orthanc's own web
applications are listed under [Advanced features](#advanced-features).

Other parts of an imaging server are separate projects. The
[Sonador authorization plugin](https://code.oak-tree.tech/oak-tree/medical-imaging/orthanc-authorization)
asks the web application whether each request is allowed. Orthanc's PostgreSQL plugin stores the
index, and a storage plugin such as
[orthanc-s3](https://code.oak-tree.tech/oak-tree/medical-imaging/orthanc-s3) stores the DICOM files.
The container image built from this repository packages all of them.

[Orthanc Sonador Plugin Architecture](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin)
describes the plugin's design.



## Deployment
An imaging server needs the container image, a PostgreSQL database for the Orthanc index, an object
store for the DICOM files, and a running Sonador web application. Kafka is optional. The
[Sonador Production Deployment Guide](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/prod.deployment-guide)
covers a whole deployment on Kubernetes. The steps for the imaging server are:

1. In the Sonador web application, create an API token and a record for the imaging server.
2. Write the [Orthanc configuration](#configuration) and mount it in `/etc/orthanc/`.
3. Apply the [database migrations](#database-migrations).
4. Start the container.
5. Check that the server registered. It is listed in the web application, and the
   [Sonador CLI](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-cli) command
   `pacs status --server <imaging server ID>` reports its connection status.

The local development stack runs the migrations in one Docker Compose service and the server in
another. A shortened copy of its two Orthanc services:

```yaml
orthanc-init-db:
  image: oaktreetech/orthanc-sonador
  volumes:
  - ./orthanc.json:/etc/orthanc/orthanc.json:ro
  entrypoint: ["bash", "-c"]
  command:
  - cd /opt/orthanc/orthanc-sonador && alembic upgrade head

orthanc:
  image: oaktreetech/orthanc-sonador
  ports:
  - 8042:8042   # HTTP: REST API and DICOMweb
  - 4242:4242   # DICOM
  volumes:
  - ./orthanc.json:/etc/orthanc/orthanc.json:ro
  environment:
    POSTGRESQL_PLUGIN_ENABLED: "true"
    PYTHON_PLUGIN_ENABLED: "true"
    DICOM_WEB_PLUGIN_ENABLED: "true"
    AUTHORIZATION_PLUGIN_ENABLED: "true"
  depends_on:
    orthanc-init-db:
      condition: service_completed_successfully
```

The full file, with the database and the proxy, is `compose/pacs-secure.yaml` in the
[environment repository](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env).
On Kubernetes the migrations run in an
[init container](https://kubernetes.io/docs/concepts/workloads/pods/init-containers/).

### Container image
CI builds the `master` branch and publishes `oaktreetech/orthanc-sonador` under these tags:

| Tag | Object storage |
| --- | --- |
| `latest` | S3 and S3-compatible stores, through orthanc-s3 |
| `gcp` | Google Cloud Storage, Azure Blob Storage and AWS S3, through the Orthanc Team storage plugins |

The plugin is installed in `/opt/orthanc/orthanc-sonador`.

### Configuration
Orthanc loads the plugin and its Lua event script through these options in its JSON configuration:

```json
{
  "PythonScript": "/opt/orthanc/orthanc-sonador/sonador-plugin.py",
  "LuaScripts": ["/opt/orthanc/orthanc-sonador/lua/SonadorEvents.lua"]
}
```

The plugin reads these sections:

```json
{
  "Sonador": {
    "SonadorUrl": "https://sonador.example.com",
    "ApiToken": "<API token>",
    "OrthancServerId": "<imaging server ID>",
    "VerifySSL": true
  },
  "PostgreSQL": {
    "EnableIndex": true,
    "EnableStorage": false,
    "Host": "orthanc-db",
    "Port": 5432,
    "Database": "images",
    "Username": "orthanc",
    "Password": "<password>"
  },
  "DicomWeb": {
    "Enable": true,
    "Root": "/dicom-web/"
  }
}
```

A working server also needs the sections for Orthanc, the authorization plugin and the storage
plugin, which
[Sonador Configuration Options](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/prod.config)
describes.

* `VerifySSL`: the plugin verifies the web application's certificate only when this is true.
* `PostgreSQL`: the plugin opens its own connections to the index database with `Host`, `Port`,
  `Database`, `Username` and `Password`, and ignores a `ConnectionUri`.
* `DicomWeb.Root`: the plugin adds its DICOMweb routes under this path.

If a section is missing or disabled:

| Section | Result |
| --- | --- |
| `Sonador` or `PostgreSQL` | The plugin raises an error while Orthanc loads it |
| `DicomWeb` missing, or its `Enable` false | Orthanc starts and the plugin logs an error. The DICOMweb routes are missing, the modalities and remotes configured in Sonador are never applied, and queued Kafka messages are not sent on schedule |

The server must reach the web application when it starts. If registration fails three times, 30
seconds apart, the plugin shuts Orthanc down.

The configuration holds a database password and an API token. Mount the file that contains them
from a Kubernetes Secret or a Docker secret, and keep it out of version control. Sonador
Configuration Options shows how to split the configuration between a ConfigMap and a Secret.

### Database migrations
The plugin's tables are managed with [Alembic](https://alembic.sqlalchemy.org/). When you upgrade
the image, apply the migrations before Orthanc starts with the new version:

```bash
cd /opt/orthanc/orthanc-sonador
alembic upgrade head
```

Alembic reads the database settings from the Orthanc configuration in `/etc/orthanc`. Run the
command in a container of the same image with the same configuration mounted, as the
`orthanc-init-db` service above does. If the configuration is elsewhere, name the file or folder in
the environment variable `ORTHANC_CONFIG_LINUX`. When it names a folder, Alembic
parses every file in it as JSON, so the folder must hold only JSON files without comments.

Never run two migration commands against the same database at once.

Run the migrations as the database role that owns Orthanc's index tables. One revision builds
indexes on the cache tables while the server runs.
[Database and migrations](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin#database-and-migrations)
has the details.



## Advanced features
| Feature | What it does | Enabled by | Documentation |
| --- | --- | --- | --- |
| Kafka export | Publishes resource, comment and worklist events to a Kafka topic, with TLS and SASL if required | A `Sonador.Kafka` section | [Data Streaming with Kafka](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.kafka) |
| Deferred deletion | Returns from a delete request immediately and removes the patient, study or series in the background, at a limited rate | `Sonador.DeferredDelete` with `Enable` set to true | [Deferred Resource Deletion and Storage Reconciliation](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin.deferred-deletion) |
| Storage reconciliation | Reports objects left in the object store with no record in the index, and removes them when an administrator asks | A `Sonador.DeferredDelete` or `Sonador.Storage` section | [Storage reconciliation](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin.deferred-deletion#storage-reconciliation) |
| Browser sessions | Lets Sonador open Orthanc Explorer 2 and the legacy explorer for a signed-in user, with the user's session kept in a cookie | Listing the cookie `sonador-orthanc-session` in the authorization plugin's `TokenCookies` option | [Browser Sessions for the Orthanc Web Applications](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.orthanc-plugin.web-session) |



## Building the image
Each Dockerfile builds the Sonador authorization plugin from source in place of the stock
one, and installs this plugin and the
[Sonador CLI](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-cli).

The CLI has its own virtual environment, `/opt/sonador-cli/.venv`, built in a separate stage
from the same base image, so its packages never replace the plugin's in the system Python. Run
it as `sonador-cli`.

| File | Base image | Builds |
| --- | --- | --- |
| `Dockerfile` | `oaktreetech/orthanc-s3` | The `latest` image, in CI. It reads the commit to build from a secret that GitLab CI supplies |
| `Dockerfile.local` | `oaktreetech/orthanc-s3` | The same image, with the commit taken from a build argument. Use it outside CI |
| `Dockerfile.gcp` | `orthancteam/orthanc` | The `gcp` image, with the SDKs for Google, Azure and AWS storage |

To build on your own machine:

```bash
DOCKER_BUILDKIT=1 docker build -f Dockerfile.local -t orthanc-sonador:local .
```

The build clones the sources from GitLab and ignores the local checkout, so only pushed commits can
be built. These build arguments select the revision (a branch, tag or commit) and default to
`master`:

| Build argument | Component |
| --- | --- |
| `CI_COMMIT_SHA` | This plugin |
| `AUTH_COMMIT_SHA` | The Sonador authorization plugin |
| `CLI_CI_COMMIT_SHA` | The Sonador CLI |

For example, to build a branch of the plugin:

```bash
DOCKER_BUILDKIT=1 docker build -f Dockerfile.local -t orthanc-sonador:my-branch \
    --build-arg CI_COMMIT_SHA=my-branch .
```




## Status probe
`maintenance/orthanc-server-status.py` runs `sonador-cli pacs status` and exits with its code:
0 when the server reaches Sonador and its index database, otherwise non-zero. Use it as the
container's liveness probe.

The CLI's connection settings come from the container environment first. A variable that is
not set, or is empty, is taken from the `Sonador` section of the Orthanc configuration:

| Variable | Orthanc `Sonador` key |
| --- | --- |
| `SONADOR_URL` | `SonadorUrl` |
| `SONADOR_APITOKEN` | `ApiToken` |
| `SONADOR_ACCESS_ID` | `AccessId` |
| `SONADOR_SECRET_KEY` | `SecretKey` |
| `SONADOR_VERIFY_SSL` | `VerifySSL` |
| `SONADOR_INTERNAL_DNS` | `InternalDns` |
| `SONADOR_IMAGING_SERVER` | `OrthancServerId` |

The configuration is read from `ORTHANC_CONFIG_LINUX` (default `/etc/orthanc`). For a folder, its
`*.json` files are read in name order and the first with a `Sonador` section is used.
`SONADOR_CLI_BINARY` overrides the CLI path (`/usr/local/bin/sonador-cli`).


## Development
The plugin runs only inside Orthanc, so development happens in the Docker Compose stack that the
[Sonador Developer Guide](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/env-local.setup-guide)
describes. The stack runs the published image. To run your working copy, enable the volume in
`compose/pacs-secure.yaml` that mounts a checkout of this repository over
`/opt/orthanc/orthanc-sonador`, and restart the Orthanc container after each change. The migration
service still runs the published image, so apply a new revision with `alembic upgrade head` inside
the Orthanc container.

### Dependencies
`requirements.txt` lists the plugin's Python dependencies. The
[Sonador IO](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-client) client and
`sonador-orthanc-common` come from the
[Sonador package repository](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/deployment.package-repository).
The image installs everything in `requirements.txt`, together with the storage SDKs in `requirements-storage-s3.txt` or
`requirements-storage-cloud.txt`.

To work against an unreleased revision of Sonador IO, clone its repository into a folder named
`sonador` at the root of this repository. Python imports it ahead of the installed package, and git ignores it.

### Tests
Run each suite as its own `pytest` command, because they set up imports differently.

| Suite | Covers | Needs |
| --- | --- | --- |
| `tests/` | The Kafka producer (its configuration, and how it queues and retains messages) and browser sessions (the launch and logout routes, the cookie and the origin check) | `pytest` only. The Orthanc SDK and the Sonador libraries are stubbed |
| `tests_runtime/` | Views, database models, deferred deletion and the storage providers, with their real dependencies | The plugin's runtime, so run it inside the plugin container |

```bash
# tests/ (the suite that CI runs)
pip install -r requirements-dev.txt
python -m pytest

# tests_runtime/, inside the plugin container
python3 -m pytest tests_runtime
```

Tests that need PostgreSQL or a storage emulator are skipped unless environment variables name the
services. Each test module's docstring lists its variables.

> **WARNING:** `SONADOR_TEST_DATABASE_URL` must name a scratch database. The tests drop and re-create
> the plugin's tables and the schemas named `sonador_test_*` in it.

### Repository layout
| Path | Contents |
| --- | --- |
| `sonador-plugin.py` | The entry point that Orthanc loads. It reads the configuration and registers every subsystem |
| `sonador_orthanc/` | The plugin package: views, database models, the cache, Kafka export, deferred deletion and storage |
| `lua/` | The Lua script that forwards Orthanc's patient, study and series update events to the plugin |
| `alembic/` | The database migrations |
| `maintenance/` | A status check that a deployment can use as a liveness probe |



## License
The Sonador Orthanc Plugin is released under the GNU Affero General Public License, version 3. See
[LICENSE](LICENSE).
