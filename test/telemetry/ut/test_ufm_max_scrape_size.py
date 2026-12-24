# Copyright 2026 Dell Inc. or its subsidiaries. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for the optional UFM per-target scrape size limit (issue #6161).

A large InfiniBand fabric can return more than the shared vmagent limit
(promscrape.maxScrapeSize, 16MB) in a single UFM response, and vmagent drops
the scrape when it does. ufm_configuration.max_scrape_size overrides that
limit for the UFM job alone, via spec.endpoints[].max_scrape_size on the UFM
VMServiceScrape. Omitting it must leave every job exactly as it was.
"""

import json
import re
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE_DIR = (
    REPO_ROOT / "src/telemetry/roles/deploy_victoria/metrics/templates"
)
TEMPLATE_NAME = "victoria-operator-vmscrape.yaml.j2"
CONFIG_INPUT = REPO_ROOT / "src/telemetry/input/telemetry_config.yml"
CONFIG_SCHEMA = (
    REPO_ROOT
    / "src/telemetry/plugins/module_utils/input_validation/schema"
    / "telemetry_config.json"
)


def _base_config(**ufm_overrides):
    """Build the minimum telemetry_config the vmscrape template needs."""
    ufm = {
        "ufm_endpoint": "172.20.44.180",
        "ufm_metrics_port": 9001,
        "scrape_interval": "30s",
        "scrape_timeout": "15s",
        "tls_mode": "self_signed",
        "auth_mode": "basic",
    }
    ufm.update(ufm_overrides)
    return {
        "telemetry_namespace": "telemetry",
        "csi_volume_exporter": {"app_name": "csi-volume-exporter"},
        "telemetry_config": {
            "telemetry_sources": {
                # idrac and powerscale stay disabled: this test is about the
                # UFM job, and keeping them off keeps the comparison documents
                # small without changing what is under test.
                "idrac": {"metrics_enabled": False, "collection_targets": []},
                "powerscale": {"metrics_enabled": False},
                "ufm": {"metrics_enabled": True},
                "vast": {"metrics_enabled": True},
            },
            "ufm_configuration": ufm,
            "vast_configuration": {
                "vast_endpoint": "172.18.44.171",
                "vast_metrics_port": 443,
                "metrics_path": "/api/prometheusmetrics/all",
                "scrape_interval": "30s",
                "scrape_timeout": "15s",
                "tls_mode": "self_signed",
                "auth_mode": "basic",
            },
        },
    }


def _ansible_bool(value):
    """Mimic Ansible's bool filter closely enough for this template."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return bool(value)


def _render(**ufm_overrides):
    """Render the vmscrape template and return its documents by name."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    # The template uses Ansible's bool filter, which plain Jinja2 lacks.
    env.filters["bool"] = _ansible_bool
    rendered = env.get_template(TEMPLATE_NAME).render(**_base_config(**ufm_overrides))
    docs = [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]
    return {d.get("metadata", {}).get("name"): d for d in docs}


def _ufm_endpoint(docs):
    """Return the single endpoint of the UFM VMServiceScrape."""
    scrape = docs["ufm-infiniband-metrics"]
    endpoints = scrape["spec"]["endpoints"]
    assert len(endpoints) == 1, "UFM scrape should define exactly one endpoint"
    return endpoints[0]


class TestUfmMaxScrapeSizeRendering:
    """The override reaches the UFM endpoint, and only when it is set."""

    def test_absent_when_not_configured(self):
        """Omitting the key must leave the UFM endpoint byte-for-byte as before."""
        endpoint = _ufm_endpoint(_render())
        assert "max_scrape_size" not in endpoint, (
            "An unset max_scrape_size must not emit the field, so the shared "
            "vmagent limit still applies"
        )

    def test_absent_when_empty_string(self):
        """The shipped default is an empty string and must behave as unset."""
        endpoint = _ufm_endpoint(_render(max_scrape_size=""))
        assert "max_scrape_size" not in endpoint

    def test_absent_when_only_whitespace(self):
        """A value of spaces is not a size and must not reach the manifest."""
        endpoint = _ufm_endpoint(_render(max_scrape_size="   "))
        assert "max_scrape_size" not in endpoint

    @pytest.mark.parametrize("size", ["64MiB", "32MB", "1GiB", "536870912B"])
    def test_present_when_configured(self, size):
        """A configured size is emitted verbatim on the UFM endpoint."""
        endpoint = _ufm_endpoint(_render(max_scrape_size=size))
        assert endpoint.get("max_scrape_size") == size

    def test_surrounding_whitespace_is_trimmed(self):
        """A stray space must not produce an invalid manifest value."""
        endpoint = _ufm_endpoint(_render(max_scrape_size="  64MiB  "))
        assert endpoint.get("max_scrape_size") == "64MiB"


class TestOtherJobsUnchanged:
    """Issue #6161 requires every other scrape job to be left alone."""

    def test_vast_never_gets_max_scrape_size(self):
        """The VAST endpoint must not inherit the UFM override."""
        docs = _render(max_scrape_size="64MiB")
        vast = docs["vast-storage-metrics"]["spec"]["endpoints"][0]
        assert "max_scrape_size" not in vast

    def test_only_ufm_endpoint_changes(self):
        """Setting the override must change the UFM document and nothing else."""
        without = _render()
        with_override = _render(max_scrape_size="64MiB")
        assert set(without) == set(with_override), "No document may appear or vanish"
        for name in without:
            if name == "ufm-infiniband-metrics":
                continue
            assert without[name] == with_override[name], (
                f"{name} changed when only the UFM limit was set"
            )

    def test_shared_vmagent_limit_is_untouched(self):
        """The shared promscrape.maxScrapeSize default must stay in place."""
        vmagent = (TEMPLATE_DIR / "victoria-operator-vmagent.yaml.j2").read_text(
            encoding="utf-8"
        )
        assert "promscrape.maxScrapeSize" in vmagent, (
            "The per-target override supplements the shared limit; it does not "
            "replace it"
        )


class TestMaxScrapeSizeContract:
    """The input file and schema must agree on the key and its units."""

    @staticmethod
    def _schema_property():
        schema = json.loads(CONFIG_SCHEMA.read_text(encoding="utf-8"))
        ufm = schema["properties"]["ufm_configuration"]["properties"]
        assert "max_scrape_size" in ufm, "max_scrape_size must be in the schema"
        return ufm["max_scrape_size"]

    def test_schema_declares_the_key_as_optional(self):
        """The key is an opt-in, so it must not be required."""
        schema = json.loads(CONFIG_SCHEMA.read_text(encoding="utf-8"))
        ufm = schema["properties"]["ufm_configuration"]
        assert "max_scrape_size" not in ufm.get("required", [])

    def test_input_file_ships_the_key_empty(self):
        """telemetry_config.yml must ship the key defaulted to empty."""
        config = yaml.safe_load(CONFIG_INPUT.read_text(encoding="utf-8"))
        ufm = config["ufm_configuration"]
        assert "max_scrape_size" in ufm, "The key must be documented in the input file"
        assert ufm["max_scrape_size"] == "", (
            "Shipping a non-empty default would change existing deployments"
        )

    @pytest.mark.parametrize(
        "value", ["64MiB", "32MB", "1GiB", "16KB", "2.5MiB", "536870912B", ""]
    )
    def test_schema_accepts_valid_sizes(self, value):
        """Documented size forms, and the empty opt-out, must validate."""
        pattern = self._schema_property()["pattern"]
        assert re.match(pattern, value), f"{value!r} should be accepted"

    @pytest.mark.parametrize(
        "value", ["64", "64 MiB", "MiB", "64mib", "-1MiB", "64Mi", "sixtyfour"]
    )
    def test_schema_rejects_sizes_without_valid_units(self, value):
        """A bare number or a bad unit must be rejected, not silently passed on."""
        pattern = self._schema_property()["pattern"]
        assert not re.match(pattern, value), f"{value!r} should be rejected"
