# Sonador Orthanc Plugin


### Dependencies
The plugin's Python dependencies are listed in `requirements.txt`, including the [Sonador IO client](https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-client) (`sonador`) from the Sonador package repository. The plugin requires the 0.4 IO line from 0.4.7 (`sonador>=0.4.7,<0.5`, pydicom 2), the first release with `sonador.apisettings.display_attrs`; IO's own runtime dependencies come from its package metadata.

```bash
pip install -r requirements.txt
```

For development against an unmerged IO revision, the local Docker stack mounts this repository into the container, and a `sonador` checkout at the repository root (ignored by git) is imported ahead of the installed package.


### Tests
Unit tests live in `tests/` and cover the Kafka producer configuration builder — the protocol and
credential matrix, every validation failure, and the log redaction of secrets.

They do **not** require the plugin's runtime: the Orthanc SDK and the Sonador imaging stack are
stubbed by `tests/conftest.py`, so the suite runs against a bare checkout with nothing installed but
pytest.

```bash
pip install -r requirements-dev.txt
python -m pytest
```

`tests_runtime/` holds tests that exercise the view classes with their real dependencies and
doubles only for the database session, the request output and the Kafka producer. They need the
plugin's runtime, so run them inside the plugin container:

```bash
python3 -m pytest tests_runtime
```

The two suites bootstrap the import system differently (`tests/` stubs the runtime, `tests_runtime/`
uses it), so run them as separate `pytest` invocations rather than one.

Tests that need PostgreSQL or a storage emulator are skipped unless the services are named in the
environment; each test module's docstring lists its variables. `SONADOR_TEST_DATABASE_URL` must name
a scratch database: the tests drop and create its Sonador tables and schemas named `sonador_test_*`.


### Kafka Transport Security
The Kafka producer supports TLS and SASL through an optional `security` block on
`Sonador.Kafka` in the Orthanc JSON configuration:

```json
"Sonador": {
  "Kafka": {
    "topic": "orthanc-index",
    "servers": ["kafka:9093"],
    "security": {
      "protocol": "SASL_SSL",
      "ssl": { "ca": "/etc/orthanc/certs/ca.pem", "verifyHostname": true },
      "sasl": {
        "mechanism": "SCRAM-SHA-512",
        "username": "orthanc",
        "passwordFile": "/run/secrets/kafka_sasl_password"
      }
    }
  }
}
```

Omit the block entirely and the producer is built with `bootstrap.servers` alone, exactly as before
the option existed — an existing PLAINTEXT deployment upgrades with no configuration change.

**Supply credentials by file reference (`passwordFile`, `keyPasswordFile`), not inline.** The Orthanc
JSON is a committed file under compose and a ConfigMap — not a Secret — under Kubernetes, so an
inline password is a secret in version control. Where both forms are present the file wins and a
warning is logged naming the key, never the value.

A configuration that cannot work fails at plugin startup with a message naming the offending key,
including a certificate or secret path that is missing or unreadable. Full key reference, the
librdkafka property each key maps to, and the validation rules are documented in [Data Streaming with
Kafka](https://code.oak-tree.tech/oak-tree/medical-imaging/imaging-development-env/-/wikis/dev.kafka).


### Database Setup
The Orthanc/Sonador plugin uses Alembic to manage a subset of tables which manage the resource cache, procedure worklists, user access controls, group-curated display attributes (`sonador_display_attribute`), and Series Tags (`sonador_tag`, including each tag's `meta` display-attribute document). These tables are separate from those managed by the PostgreSQL plugin of Orthanc and must be created by running an Alembic migration. Quickstart:

* (Production) Create an [init container (for Kubernetes)](https://kubernetes.io/docs/concepts/workloads/pods/init-containers/) to run the Alembic commands (see below).
* (Development) Use `docker exec -it <container-name>` to launch a prompt within the container to run migration commands.

Apply all database migrations:

```bash
# Switch to plugin directory in the container
cd /opt/orthanc/orthanc-sonador

# Run Alembic migrations
alembic upgrade head
```

Revision `e4b7d1a9c3f5` indexes the `parent_id` columns of the study, series and instance cache tables with `CREATE INDEX CONCURRENTLY`, outside a transaction, so writes continue while the indexes build; each build still waits for transactions already open on its table. If the migration is interrupted, run `alembic upgrade head` again: an invalid index left by the interrupted build is dropped and built again, and valid indexes are kept. If it stops with "exists with an unexpected definition", the named index is not a plain btree index on `parent_id` with the column's collation, the default operator class and the default order; drop or rename it and run the migration again. Run one migration at a time.

The deferred deletion revisions follow it: `7c3e91a5d2b4` (server configuration), `2b8f4d6a0c13`
(storage identity, pacing rows and process registry), `5d9a2c7e4f61` (deletion jobs, and a nullable
`state` column on the patient, study and series cache tables) and `9e4c1b7a3d58` (the guard in the
database). The last one creates a function, a sequence and two triggers on the Orthanc index tables
`resources` and `attachedfiles`, disabled. Creating and enabling a trigger needs the owner of those
tables; with the reference configuration the plugin and the index plugin share one role.


### Server Configuration
Settings that an administrator changes while the server runs are kept in the table
`sonador_server_configuration`, one row per key that has been set, and read from the database when
they are used: a change through one instance is seen by every instance on its next read. Each key is
declared in `sonador_orthanc/configuration.py` with its type, default and limits.

| Key | Type | Default | Limits | Use |
| --- | --- | --- | --- | --- |
| `DeferredDelete.TakeoverHoldReleaseSeconds` | integer | 60 | at least 10 | Time after which a takeover hold whose former worker never returns is released |

Routes, answered only to an administrator attached to the imaging server (the rule itself is
Sonador's authorization decision; the view also requires a superuser):

* `GET /sonador/configuration`: every declared key
* `GET /sonador/configuration/{key}`, `PUT` with `{"Value": ...}`, and `DELETE` (back to the default)

Each key is answered as `{"Key", "Value", "Default", "Minimum", "Maximum", "IsSet", "UpdatedAt",
"UpdatedBy"}`. An undeclared key answers 404; a value of the wrong type or outside its limits answers
400 with the limits, and nothing is written.


### Web Application Session
Sonador opens Orthanc Explorer 2 and the legacy explorer through the launch route, which keeps the
user's Sonador session token in a cookie so that every request of the application carries it:
API calls, preview images, links opened in a new tab, reloads and bookmarks.

* `GET /sonador/launch?token=<session token>&next=<page>` checks the token with Sonador, stores it in
  the cookie `sonador-orthanc-session` (`HttpOnly`, `SameSite=Lax`, `Path=/`) and redirects to
  `next`: `ui/app/` (the default) or `app/explorer.html`. An unknown token answers 403.
* `POST /sonador/logout` removes the cookie.

The authorization plugin has to read the cookie:

```json
"Authorization": {
    "TokenCookies": ["sonador-orthanc-session"]
}
```

A `POST`, `PUT` or `DELETE` whose only credential is the cookie (no `Authorization` or `token` header)
is refused unless its `Origin`, or without one its `Referer`, is this server: the same scheme, host and
port, a missing port standing for the scheme's default. Only `http` and `https` origins count.

* With `SessionCookie.Origins` set, the server is those origins, and the forwarded and `Host` headers play no part in the check.
* Otherwise the scheme is the proxy's `X-Forwarded-Proto`, or the scheme Orthanc serves itself
  (`SslEnabled`); the host and port are the proxy's `X-Forwarded-Host`, or `Host`. A header that
  lists several values is refused rather than guessed at.

Without `SessionCookie.Origins`, a proxy that terminates TLS must send `X-Forwarded-Proto`, and a proxy
that forwards `Host` without the port the browser used must send `X-Forwarded-Host` with it, or the
applications' own changes are refused. The proxy must set these headers itself, overwriting any
that the client sent, as nginx's `proxy_set_header` does:

```
proxy_set_header X-Forwarded-Host  $http_host;
proxy_set_header X-Forwarded-Proto $scheme;
```

| Setting (`Sonador.SessionCookie`) | Default | Use |
| --- | --- | --- |
| `Secure` | `"auto"` | `true` or `false` forces the `Secure` attribute; `"auto"` sets it when `X-Forwarded-Proto` is `https`, or, without that header, when Orthanc serves HTTPS itself (`SslEnabled`) |
| `MaxAge` | none | Lifetime of the cookie in seconds; without it the cookie lasts the browser session |
| `Origins` | none | The server's public origin, or a list of them (`"https://imaging.example"`); when set, the forwarded headers are not used for the origin check |


### Deferred Resource Deletion
A delete of a patient, study or series can be deferred: the request records a deletion job, hides the
resource and answers `202 Accepted`; a worker removes the data in small paced steps afterwards. It is
off by default. With no `Sonador.DeferredDelete` and no `Sonador.Storage` section nothing of it runs.

**Asking.** `DELETE /patients|studies|series/{id}` with the header `Prefer: respond-async`, or
`POST /tools/bulk-delete` with `"Asynchronous": true` (optional `"Priority"`). The answer is 202 with
`Location` and `{"ID": ..., "Path": ...}` (a job, or for a bulk request a submission). A request that
does not ask runs as before. While a resource has an open job, a synchronous delete, a reconstruct
and a synchronous bulk delete naming it answer 409 with the reason `open-job`.

A bulk delete, synchronous or deferred, is for a caller who holds the Delete permission (`remove`) on
this imaging server, or a superuser. The permission is the one Sonador reports for this server; grants
on single resources are not consulted. For a deferred request the plugin checks it before it accepts
anything, and refuses with 403 `forbidden-resources`. The synchronous route goes to Orthanc's own bulk
delete, and is authorized by Sonador's decision for the request (oak-tree/medical-imaging/sonador#87).

A job hides its resource from the three resolvers that read the cache: `ResourceBaseMixin.get_resource()`
(the cache routes), `DicomResourceMixin.get_resource()` (DICOMweb) and
`DicomQueryMixin.get_base_resourcelist()` (cache queries). A C-FIND answered from the cache
(`tasks/find.py`) is not filtered: it lists a resource until its job has removed it from the index.

**Configuration** (`Sonador.DeferredDelete`, defaults shown):

```json
"DeferredDelete": {
  "Enable": false, "Worker": "inprocess", "StepBudgetMs": 2000, "ThrottleMs": 1000,
  "MaxRunningJobs": 1, "MaxOpenJobs": 100, "MaxJobAgeSeconds": 604800, "OwnershipSeconds": 60,
  "BarrierRefreshSeconds": 10, "BarrierMaxAgeSeconds": 30, "MaxPendingObjects": 1000000,
  "MaxStepInstances": 50, "PurgeGraceSeconds": 900, "StorageMaxAttempts": 10
},
"Storage": { "ThrottleMs": 200, "ReadThrottleMs": 20, "RequestTimeoutSeconds": 30, "SelfCheckSeconds": 300,
  "ReconcileMinimumAgeSeconds": 86400 }
```

A deferred request is accepted only when every process with a current heartbeat reports its storage
provider active with the same storage identity, its refusal of ingest active and the `ReadCommitted`
transaction mode, at least one runs the worker, and the guard is in place; otherwise it answers 503
with the reason `not-active`. At the limits it answers 503 `admission-limit` with `Retry-After`.

**Storage providers.** The plugin reaches stored objects itself, to confirm that a job's objects are
gone and to remove what Orthanc left behind. One provider is chosen from the configuration:
oak-tree/medical-imaging/orthanc-s3 (`S3`), or the Orthanc Team plugins `AwsS3Storage`,
`AzureBlobStorage` and `GoogleCloudStorage`. Exactly one of these sections has to be present and its
plugin loaded; the provider is inactive, with its reason, under hybrid mode, with an option it does
not know, or when its self-check does not find attachments the index holds. The SDKs are installed
from `requirements-storage-s3.txt` (`Dockerfile`, `Dockerfile.local`) and
`requirements-storage-cloud.txt` (`Dockerfile.gcp`). Every provider request takes a grant from the
deployment's pacing rows and is sent once. The age of a grant is measured from just before the
statement that records it, after the row lock is held; that moment is no later than the grant. The SDK is given a connect timeout and a read timeout of
half of `RequestTimeoutSeconds` each. These are the HTTP library's limits, not a deadline for the whole
request: the connect timeout applies to each address that is tried, and the read timeout to each wait
for data. A request can therefore last longer than `RequestTimeoutSeconds`, for example when the
store's name resolves to several addresses that do not answer, or when the store keeps sending data
slowly. A request is reported only once it has ended, and one that ended after
`RequestTimeoutSeconds` is reported as a timeout. A job is bound to the
storage identity of the instance that accepted it, and is worked only by instances configured for
that store.

**Refusal of ingest.** The guard in the database refuses a new patient, study, series or instance, and
a new DICOM file, under a resource with an open job, for every process. Each process also refuses
C-STORE for such a resource with status 0xA700.

In this release a REST upload or STOW-RS instance is refused by the guard alone, with these limits:

* The sender is not told why: a REST upload answers 503 and a STOW-RS request reports the instance
  as failed (400), each with Orthanc's database error.
* The PostgreSQL index plugin treats the refusal as a transaction it may retry, and runs the upload
  again up to `MaximumConnectionRetries` times before it answers. Each refused instance therefore
  takes longer than an accepted one. With the default of 10 retries, on a local stack (Orthanc
  1.13.0, PostgreSQL index plugin 10.3, PostgreSQL 11.9 on the same host), it took about 6 seconds;
  the delay grows with the retry setting and the database's latency.
* The instance is not stored, and the sender is never told it was.

**Routes** (administrators attached to the imaging server). The view also requires a superuser. The
Sonador web application is accepted once Sonador resolves its verified server credential through the
introspection endpoint, the companion change of oak-tree/medical-imaging/sonador#87; until then the
routes refuse it.

| Route | |
| --- | --- |
| `GET /sonador/deletions`, `GET /sonador/deletions/{id}` | Jobs, with their counts, holds, store and `Waiting` |
| `POST /sonador/deletions/{id}/cancel`, `/pause`, `/resume` | Cancel (only while `accepted`), pause and resume |
| `POST /sonador/deletions/{id}/retry` | A failed job, or a conflict with `{"Revision": n, "Resolution": "include" or "leave"}` |
| `POST /sonador/deletions/{id}/release-hold` | `{"Epoch": "..."}`, after confirming the former worker is gone |
| `GET /sonador/deletion-submissions/{id}` | A bulk submission and its outcome |
| `GET /sonador/deletions/guard`, `POST /sonador/deletions/guard/disable` | The guard, whether the deployment is quiescent, and turning the guard off |
| `GET /sonador/storage` | The storage provider of each live process, and whether they agree |
| `POST /sonador/storage/reconcile` | Start a reconciliation report (`{"MinimumAgeSeconds": n}`, optional) |
| `GET /sonador/storage/reconcile/{id}` | A report: state, store, counts and removal outcomes; with `list` (`candidates`, `protected` or `foreign`), `since` and `limit`, one page of a list |
| `POST /sonador/storage/reconcile/{id}/remove` | Remove the candidates of a complete report: `{"SingleDatabase": true}`, and an optional larger `MinimumAgeSeconds` |
| `POST /sonador/storage/reconcile/{id}/resume` | Return a stopped report to the state it left |

A refusal is a JSON object with `Message` and `Reason`. Besides the reasons named above, the routes
answer `forbidden` (403, not an administrator), `invalid-body` (400), `invalid-state` (409, an action
the job's state does not allow), `not-cancellable` and `conflict-changed` (409), `guard-in-use` (409,
the guard cannot be turned off while it is needed), `unknown-job`, `unknown-hold` and
`unknown-submission` (404). The configuration routes answer `unknown-key` (404) and `invalid-value`
(400). The reconciliation routes answer `storage-inactive` (503), `storage-mismatch`, `run-unfinished`,
`not-complete` and `removal-requested` (409), `statement-required`, `age-too-low`, `invalid-body` and
`invalid-list` (400), and `unknown-run` (404).

What the actions authorize:

* **Pause** stops the job from starting new steps. A step that has already been prepared or sent to
  Orthanc can still complete, and its instances are then removed.
* **Retry of a conflict** names the conflict's `Revision`; a conflict that has changed since it was
  read answers 409 with the current one. The resolution applies to every instance the conflict
  reports:
  * `include` deletes them as they are stored now, replaced instances and instances found under the
    resource outside the recorded scope included;
  * `leave` keeps them, with their stored objects, and the resource stays with them.
* **Release of a hold** lets the job reach `purged` although the former worker may still send the
  step the hold names; confirm that process is gone first.
* **Cancel** is possible only before the first step, and makes the resource visible again.

**Changing the index plugin or the store.** An upgrade of the PostgreSQL index plugin, a restore, or
DDL on `resources` or `attachedfiles` can remove the guard; do it only when
`GET /sonador/deletions/guard` reports `Quiescent`. Change the bucket, root path, endpoint, storage
structure or encryption only when no job is open and no reconciliation report is `running` or
`removing`: a job is never confirmed against another store, and waits until its own store is
configured again; a report is stopped with `storage-identity`. To continue it, configure every
instance for its store again, make sure no other report is `running` or `removing`, and call
`POST /sonador/storage/reconcile/{id}/resume`. A stopped report does not resume by itself.

### Storage Reconciliation
An object can be left in the store with no record in the index, when a removal fails or Orthanc stops
between the index commit and the removal. A reconciliation report finds such objects through the
storage provider, the same way for every supported storage plugin, and removes them only when an
administrator asks.

* **Report.** `POST /sonador/storage/reconcile` lists the store in name order and sorts each object.
  One whose name stands for an attachment the index holds is counted. One the index does not hold is
  a *candidate* when it is older than the report's minimum age (`ReconcileMinimumAgeSeconds`, 24 hours
  by default; a request may ask for more, not less), and *protected* otherwise, because an upload
  writes its object before the index records it. One whose name does not stand for an attachment is
  *foreign*, and is never removed. A report removes nothing.
* **Removal.** Asked for once a report is `complete`, with the statement that the bucket serves one
  Orthanc database (objects written by another database cannot be told apart from orphans). It takes
  no object names: it acts on the report's candidates. The first request decides; the same request
  again changes nothing, and one with another minimum age is refused with the recorded request. Just
  before each object is removed it is checked again: an object that is gone is `absent`, and one the
  index holds again, or whose modification time, as the store reports it at that check, is younger
  than the minimum age (it was written again after the report), is `skipped`. A removal that fails is `failed`, with its error, and a later report
  lists the object again. `finished` means every candidate has an outcome, not that every one was
  removed: read the counts.
* **One report at a time.** A second report is refused while one is `running` or `removing`. A report
  is bound to the store of the instance that starts it, and starting or removing needs every instance
  to agree on that store. It is worked by the instances that run the worker
  (`Sonador.DeferredDelete.Worker`), whether or not deletion jobs are enabled; when no live worker is
  configured for its store it stops with `storage-identity`; after three failed batches in a row it
  stops with the error. A stopped report continues only through `POST .../resume`, once its store is
  configured again and no other report is unfinished. A report that is still `running` or
  `removing` needs no request: when the instance working on it stops, or its storage provider stops
  being active, another instance configured for the store takes it over after `OwnershipSeconds`.
* **Limits.** Objects orphaned before this capability was deployed cannot be told apart from later
  ones. An object written again under its name between the final check and its removal request, one
  batch, is not protected, nor is an upload whose object is older than the minimum age and not yet
  recorded in the index. Where the store keeps deleted data (versioning, soft delete), a removed object
  has no live copy but may still be retained by the bucket's policy; the report shows the retention
  state.

