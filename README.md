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
