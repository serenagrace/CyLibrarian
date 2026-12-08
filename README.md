# Cynthia sample plugin

[![Tests](https://github.com/serenagrace/cynthia-plugin/actions/workflows/tests.yml/badge.svg)](https://github.com/serenagrace/cynthia-plugin/actions/workflows/tests.yml)
[![Cynthia release](https://img.shields.io/github/v/release/serenagrace/cynthia?label=Cynthia)](https://github.com/serenagrace/cynthia/releases/latest)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-blue)](https://www.python.org/downloads/)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-orange)](LICENSE)

A minimal working example: one daemon, one cog, and an owner-only
`/sample_echo text` command.

`SampleDaemon` handles bounded IPC echo requests in its own process.
`SampleCog` defers the Discord interaction, requests the daemon, and sends
an ephemeral reply without mentions. Cynthia supplies daemon startup, the idle
service loop, and shutdown; the sample does not duplicate them.

## Create and enable a plugin

Cynthia rejects `serenagrace/cynthia-plugin` itself: it is a template, not a
loadable plugin. Create a separate repository from it, adapt the names as
described below, and publish a stable release tag. Add the new repository to
Cynthia's working-directory `plugins.toml`, using its actual owner, repository,
manifest name, and release tag:

```toml
[[plugins]]
name = "example"
repository = "your-account/cynthia-example"
ref = "v1.0.0"
```

Set `name` to the manifest name if it differs from the repository name. This
short repository form requires Cynthia 2.0.3 or later. Older hosts require a full
GitHub HTTPS URL. If you already use a `plugins = [...]` array, add this entry
as an inline table rather than combining it with `[[plugins]]` sections. Omit
`ref` to follow stable release tags; branch names are not valid refs on
Cynthia 2.0.5.

Restart Cynthia to install and load it.
Only install plugins you trust: plugins are not sandboxed. Plugin installation
requires a non-root Python 3.11 virtual environment.

## Develop

Clone this repository and use a non-root virtual environment:

```bash
python3.11 -m venv env
source env/bin/activate
python -m pip install "cynthia @ git+https://github.com/serenagrace/cynthia.git@v2.0.5"
python -m pip install -e ".[dev]"
pre-commit install --install-hooks
bin/black.sh
python -m cynthia.plugin_conformance .
python -m pytest -m "not discord_live" -q
```

The sample uses interfaces available in Cynthia 2.0.0 and later and is tested
against 2.0.5. The hooks check isort and Black on commits and pushes. Activate
`env` before running `bin/black.sh`.

CI checks formatting, plugin conformance, and tests against a published Cynthia
release tag. Set the repository variable `CYNTHIA_RELEASE_TAG` to the release
used for your plugin's publication; otherwise CI uses the latest release.
Use `bin/bump_version.py` to update the plugin version, and publish tested
commits with immutable version tags.

## Adapt

Rename the project, Python package, plugin name, daemon class, and command to
unique names, and update their manifest references. Put subsystem work in the
daemon; keep Discord adaptation in the cog. Add configuration, permissions,
dependencies, or hooks only when your plugin actually needs them.
Keep the offline real-host test and extend it for your plugin's commands and
configuration. Mock external services and hardware, not Cynthia's host APIs.
