from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("toolkit", ROOT / "scripts/toolkit.py")
assert spec and spec.loader
toolkit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = toolkit
spec.loader.exec_module(toolkit)


class RepositoryTests(unittest.TestCase):
    maxDiff = None

    def test_mode_files_are_unambiguous(self) -> None:
        self.assertEqual([p.name for p in toolkit.compose_files("core")], ["compose.yaml"])
        self.assertEqual(
            [p.name for p in toolkit.compose_files("evaluation")],
            ["compose.yaml", "compose.evaluation.yaml"],
        )
        self.assertEqual(
            [p.name for p in toolkit.compose_files("corporate")],
            ["compose.yaml", "compose.corporate.yaml"],
        )

    def test_static_policy(self) -> None:
        self.assertEqual(toolkit.static_validate(), [])

    def test_exact_images_are_committed_with_reviewable_overrides(self) -> None:
        base = toolkit.yaml_load(ROOT / "compose.yaml")
        evaluation = toolkit.yaml_load(ROOT / "compose.evaluation.yaml")
        expressions = {
            **{name: value["image"] for name, value in base["services"].items() if "image" in value},
            **{
                name: value["image"]
                for name, value in evaluation["services"].items()
                if "image" in value
            },
        }
        defaults = {name: toolkit.image_default(value) for name, value in expressions.items()}
        self.assertEqual(defaults, toolkit.EXACT_IMAGES)
        env = toolkit.parse_env(ROOT / ".env.example")
        for service, expected in toolkit.EXACT_IMAGES.items():
            variable = toolkit.IMAGE_ENV_VARS[service]
            self.assertEqual(toolkit.image_variable(expressions[service]), variable)
            self.assertEqual(env[variable], expected)
            self.assertFalse(expected.endswith(":latest"))

    def test_host_ports_are_loopback_bound(self) -> None:
        for file in ("compose.yaml", "compose.evaluation.yaml", "compose.debug.yaml"):
            data = toolkit.yaml_load(ROOT / file)
            for service in data.get("services", {}).values():
                for port in service.get("ports", []) or []:
                    self.assertIsInstance(port, str)
                    self.assertTrue(port.startswith("127.0.0.1:"), port)

    def test_default_published_services_are_only_user_facing(self) -> None:
        base = toolkit.yaml_load(ROOT / "compose.yaml")["services"]
        evaluation = toolkit.yaml_load(ROOT / "compose.evaluation.yaml")["services"]
        corporate = toolkit.yaml_load(ROOT / "compose.corporate.yaml")["services"]

        self.assertEqual(
            {name for name, service in base.items() if service.get("ports")},
            {"otel-collector", "grafana"},
        )
        self.assertEqual(
            base["otel-collector"]["ports"],
            [
                "127.0.0.1:${OTLP_GRPC_PORT:-4317}:4317",
                "127.0.0.1:${OTLP_HTTP_PORT:-4318}:4318",
                "127.0.0.1:${OTEL_HEALTH_PORT:-13133}:13133",
            ],
        )
        self.assertEqual(
            {name for name, service in evaluation.items() if service.get("ports")},
            {"phoenix"},
        )
        self.assertFalse(any(service.get("ports") for service in corporate.values()))

    def test_debug_overlay_publishes_only_backend_apis(self) -> None:
        debug = toolkit.yaml_load(ROOT / "compose.debug.yaml")["services"]
        self.assertEqual(
            debug,
            {
                "prometheus": {"ports": ["127.0.0.1:${PROMETHEUS_PORT:-9090}:9090"]},
                "loki": {"ports": ["127.0.0.1:${LOKI_PORT:-3100}:3100"]},
                "tempo": {"ports": ["127.0.0.1:${TEMPO_PORT:-3200}:3200"]},
            },
        )

    def test_evaluation_options_only_reference_reviewed_overlays(self) -> None:
        options = toolkit.yaml_load(ROOT / "compose.evaluation-options.yaml")["services"]
        evaluation = toolkit.yaml_load(ROOT / "compose.evaluation.yaml")["services"]
        for service in ("prometheus", "loki", "tempo", "grafana"):
            if service == "grafana":
                variable, default, enabled = "EVALUATION_GRAFANA", "standard", "insights"
            else:
                variable, default, enabled = "EVALUATION_BACKENDS", "private", "debug"
            self.assertEqual(evaluation[service]["extends"], {
                "file": "compose.evaluation-options.yaml",
                "service": service + "-${" + variable + ":-" + default + "}",
            })
            self.assertEqual(options[f"{service}-{default}"], {})
            self.assertEqual(options[f"{service}-{enabled}"], {
                "extends": {"file": f"compose.{enabled}.yaml", "service": service},
            })
        self.assertEqual(evaluation["tempo"]["volumes"], [{
            "type": "bind", "source": "${EVALUATION_TEMPO_CONFIG:-./config/tempo/tempo.yml}",
            "target": "/etc/tempo/tempo.yml", "read_only": True,
        }])

    def test_evaluation_resolved_defaults_and_opt_ins(self) -> None:
        compose = toolkit.find_compose()
        if not compose:
            self.skipTest("Compose CLI unavailable")
        env = {**os.environ, **toolkit.parse_env(ROOT / ".env.example")}
        for key in ("EVALUATION_BACKENDS", "EVALUATION_GRAFANA", "EVALUATION_TEMPO_CONFIG"):
            env.pop(key, None)
        command = compose + ["--env-file", ".env.example", *toolkit.compose_args("evaluation")]

        def resolve(*extra, **overrides):
            data = subprocess.check_output(
                command + list(extra) + ["config", "--format", "json"],
                cwd=ROOT, env={**env, **overrides}, text=True,
            )
            return json.loads(data)["services"]

        default = resolve()
        for name in ("prometheus", "loki", "tempo"):
            self.assertFalse(default[name].get("ports"))
        self.assertFalse(any("insights" in v["target"] for v in default["grafana"]["volumes"]))
        explicit = resolve("-f", "compose.debug.yaml", "-f", "compose.insights.yaml")
        selected = resolve(EVALUATION_BACKENDS="debug", EVALUATION_GRAFANA="insights",
                           EVALUATION_TEMPO_CONFIG="./config/tempo/corporate.yml")
        for name in ("prometheus", "loki", "tempo"):
            self.assertEqual(selected[name]["ports"], explicit[name]["ports"])
        self.assertEqual(selected["grafana"]["volumes"], explicit["grafana"]["volumes"])
        for services, filename in ((default, "tempo.yml"), (selected, "corporate.yml")):
            mounts = [v for v in services["tempo"]["volumes"] if v["target"] == "/etc/tempo/tempo.yml"]
            self.assertEqual(len(mounts), 1)
            self.assertTrue(mounts[0]["read_only"])
            self.assertEqual(Path(mounts[0]["source"]).name, filename)

    def test_postgres_18_uses_the_version_aware_volume_root(self) -> None:
        evaluation = toolkit.yaml_load(ROOT / "compose.evaluation.yaml")
        volumes = evaluation["services"]["postgres"]["volumes"]
        self.assertIn("phoenix-postgres-data:/var/lib/postgresql", volumes)
        self.assertNotIn("phoenix-postgres-data:/var/lib/postgresql/data", volumes)
        self.assertEqual(
            evaluation["services"]["otel-collector"]["depends_on"],
            {
                "loki": {"condition": "service_started"},
                "tempo": {"condition": "service_started"},
                "phoenix": {"condition": "service_started"},
            },
        )

    def test_evaluation_phoenix_keeps_the_persistent_agent_disabled(self) -> None:
        evaluation = toolkit.yaml_load(ROOT / "compose.evaluation.yaml")
        environment = evaluation["services"]["phoenix"]["environment"]
        self.assertEqual(environment["PHOENIX_DISABLE_AGENT_ASSISTANT"], "true")

    def test_prometheus_is_not_an_otlp_or_remote_write_receiver(self) -> None:
        text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn("--web.enable-remote-write-receiver", text)
        self.assertNotIn("--web.enable-otlp-receiver", text)

    def test_collector_pipelines_reference_declared_components(self) -> None:
        for path in sorted((ROOT / "config/otel-collector").glob("*.yaml")):
            data = toolkit.yaml_load(path)
            declared = {
                "receivers": set(data["receivers"]),
                "processors": set(data["processors"]),
                "exporters": set(data["exporters"]),
            }
            for pipeline_name, pipeline in data["service"]["pipelines"].items():
                for kind in declared:
                    self.assertFalse(
                        set(pipeline[kind]) - declared[kind],
                        (path.name, pipeline_name, kind, pipeline[kind]),
                    )
                self.assertEqual(pipeline["processors"][0], "memory_limiter")
                if pipeline_name.endswith("/source"):
                    self.assertNotEqual(path.name, "corporate.yaml")
                    self.assertEqual(
                        pipeline["processors"],
                        [
                            "memory_limiter",
                            "resource/source_metadata",
                        ],
                    )
                    self.assertEqual(pipeline["receivers"], ["otlp"])
                    self.assertEqual(
                        pipeline["exporters"],
                        ["otlphttp/source"],
                    )
                    continue
                privacy = (
                    "transform/corporate_allowlist"
                    if path.name == "corporate.yaml"
                    else "transform/privacy"
                )
                self.assertIn("transform/privacy_initial", pipeline["processors"])
                self.assertIn("transform/ai_agent", pipeline["processors"])
                self.assertIn(privacy, pipeline["processors"])
                initial_index = pipeline["processors"].index("transform/privacy_initial")
                canonical_index = pipeline["processors"].index("transform/ai_agent")
                privacy_index = pipeline["processors"].index(privacy)
                self.assertLess(initial_index, canonical_index)
                self.assertLess(canonical_index, privacy_index)
                for index, processor in enumerate(pipeline["processors"]):
                    if processor.startswith("batch/"):
                        self.assertGreater(index, privacy_index)

    def test_privacy_profiles_clear_payload_and_non_attribute_free_text(self) -> None:
        for name in ("core.yaml", "evaluation.yaml"):
            text = (ROOT / "config/otel-collector" / name).read_text(encoding="utf-8")
            for statement in (
                'delete_key(attributes, "prompt")',
                'delete_key(attributes, "response")',
                'delete_key(attributes, "tool.result")',
                'set(body, "AI telemetry metadata event")',
                'set(status.message, "")',
                'set(trace_state, "")',
            ):
                self.assertIn(statement, text, (name, statement))
            config = toolkit.yaml_load(ROOT / "config/otel-collector" / name)
            self.assertEqual(
                config["processors"]["transform/privacy"]["error_mode"],
                "propagate",
            )
            statements = "\n".join(
                statement
                for group in config["processors"]["transform/privacy"]["trace_statements"]
                for statement in group["statements"]
            )
            self.assertTrue(any(x in statements for x in (r"tool(?:\.call)?", r"tool(?:\\.call)?")))
            self.assertTrue(any(x in statements for x in (r"gen_ai\.(?:prompt|completion", r"gen_ai\\.(?:prompt|completion")))

    def test_corporate_allowlist_preserves_only_bounded_ai_agent_metadata(self) -> None:
        text = (ROOT / "config/otel-collector/corporate.yaml").read_text(
            encoding="utf-8"
        )
        for attribute in (
            "ai_agent.provider",
            "ai_agent.product",
            "ai_agent.surface",
            "ai_agent.operation",
            "ai_agent.tool.category",
            "ai_agent.model.family",
            "ai_agent.evidence.class",
        ):
            self.assertIn(attribute, text)
        self.assertNotIn('"ai_agent.session.id"', text)
        self.assertNotIn('"ai_agent.user.id"', text)
        self.assertIn('"model_id"', text)

    def test_opt_in_content_size_metrics_are_allowlisted_only_outside_corporate(self) -> None:
        for name in ("core.yaml", "evaluation.yaml"):
            config = toolkit.yaml_load(ROOT / "config/otel-collector" / name)
            groups = config["processors"]["transform/privacy"]["metric_statements"]
            statements = "\n".join(
                statement for group in groups for statement in group["statements"]
            )
            self.assertIn('"content_scope"', statements, name)
            self.assertIn('"measurement_method"', statements, name)
            canonical = "\n".join(
                statement
                for group in config["processors"]["transform/ai_agent"][
                    "metric_statements"
                ]
                for statement in group["statements"]
            )
            self.assertIn(
                'set(attributes["content_scope"], "user_prompt")', canonical, name
            )
            self.assertIn(
                'set(attributes["content_scope"], "hook_tool_response")',
                canonical,
                name,
            )
            self.assertIn(
                'set(attributes["measurement_method"], "utf8_bytes")', canonical, name
            )
            self.assertIn(
                'delete_key(attributes, "content_scope")', canonical, name
            )
            self.assertIn(
                'delete_key(attributes, "measurement_method")', canonical, name
            )

        corporate = toolkit.yaml_load(ROOT / "config/otel-collector/corporate.yaml")
        filter_config = corporate["processors"][
            "filter/corporate_drop_opt_in_content_size"
        ]
        self.assertEqual(filter_config["error_mode"], "propagate")
        self.assertEqual(
            filter_config["metric_conditions"],
            [
                'metric.name == "ai_agent.observed.user_prompt.bytes"',
                'metric.name == "ai_agent.observed.mcp_tool_response.bytes"',
                'IsMatch(metric.name, "^codex[._]local[._]")',
            ],
        )
        processors = corporate["service"]["pipelines"]["metrics"]["processors"]
        self.assertLess(
            processors.index("transform/corporate_allowlist"),
            processors.index("filter/corporate_drop_opt_in_content_size"),
        )
        self.assertLess(
            processors.index("filter/corporate_drop_opt_in_content_size"),
            processors.index("batch/metrics"),
        )

    def test_claude_native_token_usage_mapping_is_provider_owned(self) -> None:
        for name in ("core.yaml", "evaluation.yaml", "corporate.yaml"):
            config = toolkit.yaml_load(ROOT / "config/otel-collector" / name)
            transform = config["processors"]["transform/ai_agent"]
            resource_statements = "\n".join(
                statement
                for signal in ("trace_statements", "log_statements", "metric_statements")
                for group in transform[signal]
                if group["context"] == "resource"
                for statement in group["statements"]
            )
            metric_statements = "\n".join(
                statement
                for group in transform["metric_statements"]
                for statement in group["statements"]
            )
            self.assertIn('"claude-code"', resource_statements, name)
            self.assertIn('"claude-code-desktop"', resource_statements, name)
            self.assertIn('"anthropic"', resource_statements, name)
            self.assertIn(
                'copy_metric(name="ai_agent.request.token_usage.total") where name == "claude_code.token.usage"',
                metric_statements,
                name,
            )
            for source, canonical in (
                ("input", "input"),
                ("output", "output"),
                ("cacheRead", "cached_input"),
                ("cacheCreation", "cache_write_input"),
            ):
                self.assertIn(
                    f'set(attributes["token_type"], "{canonical}") '
                    f'where metric.name == "ai_agent.request.token_usage.total" '
                    f'and attributes["type"] == "{source}"',
                    metric_statements,
                    name,
                )
            self.assertIn('attributes["skill.name"]', metric_statements, name)
            self.assertIn('attributes["mcp_server.name"]', metric_statements, name)
            self.assertIn('attributes["mcp_tool.name"]', metric_statements, name)

        corporate = toolkit.yaml_load(ROOT / "config/otel-collector/corporate.yaml")
        corporate_statements = "\n".join(
            statement
            for group in corporate["processors"]["transform/ai_agent"][
                "metric_statements"
            ]
            for statement in group["statements"]
        )
        self.assertIn(
            'delete_key(attributes, "skill_id") where metric.name == '
            '"ai_agent.request.token_usage.total"',
            corporate_statements,
        )

    def test_phoenix_hybrid_routing_and_exporter_are_explicit(self) -> None:
        for filename, expected, trace_id in (
            ("phoenix-selected-trace.json", True, toolkit.TRACE_SELECTED),
            ("phoenix-rejected-trace.json", False, toolkit.TRACE_REJECTED),
        ):
            payload = json.loads((ROOT / "examples/otlp" / filename).read_text())
            resource = payload["resourceSpans"][0]
            attrs = resource["resource"]["attributes"]
            selection = next(x["value"] for x in attrs if x["key"] == "ai_context.export.phoenix")
            project = next(x["value"] for x in attrs if x["key"] == "openinference.project.name")
            observed_trace = resource["scopeSpans"][0]["spans"][0]["traceId"]
            self.assertEqual(selection, {"boolValue": expected})
            self.assertEqual(project, {"stringValue": toolkit.PHOENIX_PROJECT})
            self.assertEqual(observed_trace, trace_id)

        config = toolkit.yaml_load(ROOT / "config/otel-collector/evaluation.yaml")
        protocols = config["receivers"]["otlp"]["protocols"]
        self.assertTrue(protocols["grpc"]["include_metadata"])
        self.assertTrue(protocols["http"]["include_metadata"])
        pipeline = config["service"]["pipelines"]["traces/phoenix"]
        self.assertEqual(pipeline["exporters"], ["otlphttp/phoenix"])
        self.assertLess(
            pipeline["processors"].index("transform/privacy"),
            pipeline["processors"].index("attributes/phoenix-routing"),
        )
        self.assertLess(
            pipeline["processors"].index("transform/privacy"),
            pipeline["processors"].index("filter/phoenix-openinference"),
        )
        self.assertLess(
            pipeline["processors"].index("filter/phoenix-openinference"),
            pipeline["processors"].index("attributes/phoenix-routing"),
        )
        self.assertLess(
            pipeline["processors"].index("filter/phoenix-routing"),
            pipeline["processors"].index("attributes/phoenix-routing-cleanup"),
        )
        compatibility = config["processors"]["filter/phoenix-openinference"]
        self.assertEqual(compatibility["error_mode"], "propagate")
        self.assertEqual(
            compatibility["traces"]["span"],
            ['attributes["openinference.span.kind"] == nil'],
        )
        route_action = config["processors"]["attributes/phoenix-routing"]["actions"][0]
        self.assertEqual(
            route_action["from_context"],
            f"metadata.{toolkit.PHOENIX_ROUTING_HEADER}",
        )
        self.assertEqual(route_action["default_value"], "true")
        cleanup_action = config["processors"][
            "attributes/phoenix-routing-cleanup"
        ]["actions"][0]
        self.assertEqual(cleanup_action["key"], toolkit.PHOENIX_ROUTING_ATTRIBUTE)
        self.assertEqual(cleanup_action["action"], "delete")

        for filename, trace_id in (
            ("phoenix-default-trace.json", toolkit.TRACE_PHOENIX_DEFAULT),
            ("phoenix-header-true-trace.json", toolkit.TRACE_PHOENIX_HEADER_TRUE),
            ("phoenix-header-false-trace.json", toolkit.TRACE_PHOENIX_HEADER_FALSE),
        ):
            payload = json.loads((ROOT / "examples/otlp" / filename).read_text())
            resource = payload["resourceSpans"][0]
            attrs = resource["resource"]["attributes"]
            self.assertFalse(
                any(x["key"] == "ai_context.export.phoenix" for x in attrs)
            )
            self.assertEqual(
                resource["scopeSpans"][0]["spans"][0]["traceId"], trace_id
            )
        exporter = config["exporters"]["otlphttp/phoenix"]
        self.assertEqual(exporter["endpoint"], "http://phoenix:6006")
        self.assertEqual(exporter["headers"]["x-project-name"], toolkit.PHOENIX_PROJECT)

        generic = json.loads(
            (ROOT / "examples/otlp/phoenix-generic-trace.json").read_text()
        )
        generic_span = generic["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(generic_span["traceId"], toolkit.TRACE_PHOENIX_GENERIC)
        self.assertFalse(
            any(
                attribute["key"] == "openinference.span.kind"
                for attribute in generic_span.get("attributes", [])
            )
        )

    def test_corporate_mode_is_allowlist_only_and_has_no_phoenix(self) -> None:
        compose = (ROOT / "compose.corporate.yaml").read_text(encoding="utf-8")
        self.assertNotIn("phoenix:", compose)
        self.assertNotIn("postgres:", compose)
        config = toolkit.yaml_load(ROOT / "config/otel-collector/corporate.yaml")
        self.assertIn("transform/corporate_allowlist", config["processors"])
        self.assertNotIn("transform/privacy", config["processors"])
        self.assertFalse(any("phoenix" in name for name in config["exporters"]))
        self.assertEqual(
            config["processors"]["transform/corporate_allowlist"]["error_mode"],
            "propagate",
        )
        text = (ROOT / "config/otel-collector/corporate.yaml").read_text(encoding="utf-8")
        self.assertGreaterEqual(text.count("context: scope"), 3)
        self.assertIn('set(name, "AI telemetry operation")', text)
        self.assertIn('set(name, "AI telemetry event")', text)
        self.assertIn('set(body, "AI telemetry metadata event")', text)
        self.assertIn('set(status.message, "")', text)
        self.assertIn('set(trace_state, "")', text)
        self.assertIn('set(description, "")', text)

    def test_metric_allowlists_exclude_high_cardinality_identifiers(self) -> None:
        forbidden = {
            "session.id",
            "conversation.id",
            "prompt.id",
            "ai_context.workflow.id",
            "ai_context.task.id",
            "ai_context.validation.fingerprint",
            "ai_context.user.pseudonym",
            "absolute_path",
        }
        for path in sorted((ROOT / "config/otel-collector").glob("*.yaml")):
            data = toolkit.yaml_load(path)
            transform = (
                "transform/corporate_allowlist"
                if path.name == "corporate.yaml"
                else "transform/privacy"
            )
            groups = data["processors"][transform]["metric_statements"]
            statements = "\n".join(statement for group in groups for statement in group["statements"])
            for field in forbidden:
                self.assertNotIn(f'"{field}"', statements, (path.name, field))

    def test_prometheus_exporter_uses_stable_names_without_exemplars(self) -> None:
        for path in sorted((ROOT / "config/otel-collector").glob("*.yaml")):
            data = toolkit.yaml_load(path)
            exporter = data["exporters"]["prometheus"]
            self.assertFalse(exporter["enable_open_metrics"])
            self.assertTrue(exporter["without_scope_info"])
            self.assertEqual(
                exporter["translation_strategy"],
                "UnderscoreEscapingWithoutSuffixes",
            )

    def test_agent_role_and_exact_model_are_mapped_before_raw_model_is_removed(self) -> None:
        from scripts.session_usage import MODEL_NAME

        for path in (ROOT / "config/otel-collector").glob("*.yaml"):
            processors = toolkit.yaml_load(path)["processors"]
            statements = processors["transform/privacy_initial"]["metric_statements"][-1]["statements"]
            admission = next(line for line in statements if 'set(attributes["model"], "unmapped")' in line)
            self.assertIn(f'"^{MODEL_NAME.pattern}$"', admission)
            self.assertIn('IsMatch(resource.attributes["service.name"], "^(codex-app-server|codex_exec|codex_cli_rs|Codex Desktop)$")', admission)
            mapping = processors["transform/ai_agent"]["metric_statements"][-1]["statements"]
            copy = next(line for line in mapping if 'set(attributes["model_id"], attributes["model"])' in line)
            self.assertLess(mapping.index(copy), mapping.index(next(line for line in mapping if 'delete_key(attributes, "model")' in line)))
            self.assertIn('attributes["model"] != "codex-auto-review"', copy)

    def test_prometheus_rate_card_is_versioned_and_exact_model_only(self) -> None:
        prometheus = toolkit.yaml_load(ROOT / "config/prometheus/prometheus.yml")
        self.assertEqual(prometheus["rule_files"], ["/etc/prometheus/rules/*.yml"])
        compose = toolkit.yaml_load(ROOT / "compose.yaml")
        self.assertIn(
            "${PROMETHEUS_RULES_DIR:-./config/prometheus/rules}:/etc/prometheus/rules:ro",
            compose["services"]["prometheus"]["volumes"],
        )

        config = toolkit.yaml_load(ROOT / "config/prometheus/rules/ai-agent-cost.yml")
        rules = config["groups"][0]["rules"]
        prices = [rule for rule in rules if rule["record"] == "ai_agent_token_price_usd_per_million"]
        self.assertEqual(len(prices), 28)
        expected = {
            ("gpt-5.6-sol", "input_uncached"): 5.0,
            ("gpt-5.6-sol", "input_cached"): 0.5,
            ("gpt-5.6-sol", "input_cache_write"): 6.25,
            ("gpt-5.6-sol", "output"): 30.0,
            ("gpt-5.6-terra", "input_uncached"): 2.0,
            ("gpt-5.6-terra", "input_cached"): 0.2,
            ("gpt-5.6-terra", "input_cache_write"): 2.5,
            ("gpt-5.6-terra", "output"): 12.0,
            ("gpt-5.6-luna", "input_uncached"): 0.2,
            ("gpt-5.6-luna", "input_cached"): 0.02,
            ("gpt-5.6-luna", "input_cache_write"): 0.25,
            ("gpt-5.6-luna", "output"): 1.2,
            ("gpt-6-astra", "input_uncached"): 10.0,
            ("gpt-6-astra", "input_cached"): 1.0,
            ("gpt-6-astra", "input_cache_write"): 12.5,
            ("gpt-6-astra", "output"): 50.0,
            ("gpt-6-sol", "input_uncached"): 2.0,
            ("gpt-6-sol", "input_cached"): 0.2,
            ("gpt-6-sol", "input_cache_write"): 2.5,
            ("gpt-6-sol", "output"): 10.0,
            ("gpt-6.1-sol", "input_uncached"): 2.0,
            ("gpt-6.1-sol", "input_cached"): 0.1,
            ("gpt-6.1-sol", "input_cache_write"): 2.5,
            ("gpt-6.1-sol", "output"): 10.0,
            ("gpt-6-luna", "input_uncached"): 0.1,
            ("gpt-6-luna", "input_cached"): 0.01,
            ("gpt-6-luna", "input_cache_write"): 0.125,
            ("gpt-6-luna", "output"): 0.5,
        }
        api_rate_cards = {
            "gpt-5.6-sol": "openai-api-2026-08-12",
            "gpt-5.6-terra": "openai-api-2026-08-12",
            "gpt-5.6-luna": "openai-api-2026-08-12",
            "gpt-6-astra": "openai-api-2026-09-07",
            "gpt-6-sol": "openai-api-2026-09-23",
            "gpt-6.1-sol": "openai-api-2026-10-01",
            "gpt-6-luna": "openai-api-2026-09-23",
        }
        observed = {}
        for rule in prices:
            labels = rule["labels"]
            self.assertEqual(labels["ai_agent_provider"], "openai")
            self.assertEqual(labels["currency"], "USD")
            self.assertEqual(
                labels["rate_card_version"], api_rate_cards[labels["model_id"]]
            )
            self.assertEqual(
                labels["rate_card_source"],
                "official_openai_pricing"
                if labels["model_id"] in {"gpt-6-sol", "gpt-6-luna"}
                else "official_openai_model_pages",
            )
            self.assertEqual(labels["pricing_scope"], "base_standard_context")
            value = float(rule["expr"].removeprefix("vector(").removesuffix(")"))
            observed[(labels["model_id"], labels["usage_class"])] = value
        self.assertEqual(observed, expected)
        self.assertFalse(any("codex-auto-review" in str(rule) for rule in prices))

        credit_rates = [
            rule for rule in rules if rule["record"] == "ai_agent_token_credit_per_million"
        ]
        self.assertEqual(len(credit_rates), 21)
        expected_credits = {
            ("gpt-5.6-sol", "input_uncached"): 125.0,
            ("gpt-5.6-sol", "input_cached"): 12.5,
            ("gpt-5.6-sol", "output"): 750.0,
            ("gpt-5.6-terra", "input_uncached"): 50.0,
            ("gpt-5.6-terra", "input_cached"): 5.0,
            ("gpt-5.6-terra", "output"): 300.0,
            ("gpt-5.6-luna", "input_uncached"): 5.0,
            ("gpt-5.6-luna", "input_cached"): 0.5,
            ("gpt-5.6-luna", "output"): 30.0,
            ("gpt-6-astra", "input_uncached"): 250.0,
            ("gpt-6-astra", "input_cached"): 25.0,
            ("gpt-6-astra", "output"): 1250.0,
            ("gpt-6-sol", "input_uncached"): 50.0,
            ("gpt-6-sol", "input_cached"): 5.0,
            ("gpt-6-sol", "output"): 250.0,
            ("gpt-6.1-sol", "input_uncached"): 50.0,
            ("gpt-6.1-sol", "input_cached"): 2.5,
            ("gpt-6.1-sol", "output"): 250.0,
            ("gpt-6-luna", "input_uncached"): 2.5,
            ("gpt-6-luna", "input_cached"): 0.25,
            ("gpt-6-luna", "output"): 12.5,
        }
        credit_rate_cards = {
            "gpt-5.6-sol": "openai-codex-credits-2026-08-12",
            "gpt-5.6-terra": "openai-codex-credits-2026-08-12",
            "gpt-5.6-luna": "openai-codex-credits-2026-08-12",
            "gpt-6-astra": "openai-codex-credits-2026-09-07",
            "gpt-6-sol": "openai-codex-credits-2026-09-23",
            "gpt-6.1-sol": "openai-codex-credits-2026-10-01",
            "gpt-6-luna": "openai-codex-credits-2026-09-23",
        }
        observed_credits = {}
        for rule in credit_rates:
            labels = rule["labels"]
            self.assertEqual(labels["credit_unit"], "credits")
            self.assertEqual(
                labels["rate_card_version"], credit_rate_cards[labels["model_id"]]
            )
            self.assertEqual(labels["rate_card_source"], "official_codex_pricing")
            self.assertEqual(labels["pricing_scope"], "published_token_classes")
            value = float(rule["expr"].removeprefix("vector(").removesuffix(")"))
            observed_credits[(labels["model_id"], labels["usage_class"])] = value
        self.assertEqual(observed_credits, expected_credits)
        self.assertFalse(
            any(rule["labels"]["usage_class"] == "input_cache_write" for rule in credit_rates)
        )

        accounting = [rule for rule in rules if rule["record"] == "ai_agent_token_usage_total"]
        self.assertEqual(len(accounting), 4)
        self.assertEqual(
            {rule["labels"]["usage_class"] for rule in accounting},
            {"input_uncached", "input_cached", "input_cache_write", "output"},
        )
        for rule in accounting:
            self.assertIn('model_id!=""', rule["expr"])
            self.assertIn('agent_role!=""', rule["expr"])
            self.assertIn("agent_role", rule["expr"])
            self.assertIn("service_namespace", rule["expr"])
            self.assertIn("ai_agent_request_token_usage_total", rule["expr"])
            self.assertIn("skill_id", rule["expr"])
            self.assertIn("mcp_server_name", rule["expr"])
            self.assertIn("mcp_tool_name", rule["expr"])
            self.assertEqual(rule["labels"]["accounting_schema"], "v2")
        cost = next(rule for rule in rules if rule["record"] == "ai_agent_estimated_cost_usd_total")
        self.assertIn("group_left", cost["expr"])
        self.assertIn("rate_card_version", cost["expr"])
        self.assertIn('model_id!=""', cost["expr"])
        self.assertIn('agent_role!=""', cost["expr"])
        self.assertIn('accounting_schema="v2"', cost["expr"])
        credits = next(
            rule for rule in rules if rule["record"] == "ai_agent_estimated_credit_usage_total"
        )
        self.assertIn('ai_agent_product="codex"', credits["expr"])
        self.assertIn("ai_agent_token_credit_per_million", credits["expr"])
        self.assertIn('accounting_schema="v2"', credits["expr"])
        unpriced = {
            rule["record"]
            for rule in rules
            if rule["record"].startswith("ai_agent_unpriced_")
        }
        self.assertEqual(
            unpriced,
            {
                "ai_agent_unpriced_api_token_usage_total",
                "ai_agent_unpriced_credit_token_usage_total",
            },
        )

        fixture = json.loads(
            toolkit.render_fixture(
                ROOT / "examples/otlp/codex-cost-accounting-metrics.json"
            ).decode("utf-8")
        )
        points = fixture["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0][
            "histogram"
        ]["dataPoints"]
        self.assertEqual(
            {
                next(
                    attribute["value"]["stringValue"]
                    for attribute in point["attributes"]
                    if attribute["key"] == "model"
                )
                for point in points
            },
            {"gpt-6-astra"},
        )
        token_values = {
            next(
                attribute["value"]["stringValue"]
                for attribute in point["attributes"]
                if attribute["key"] == "token_type"
            ): point["sum"]
            for point in points
        }
        accounting_values = {
            "input_uncached": token_values["input"]
            - token_values["cached_input"]
            - token_values["cache_write_input"],
            "input_cached": token_values["cached_input"],
            "input_cache_write": token_values["cache_write_input"],
            "output": token_values["output"],
        }
        self.assertEqual(
            accounting_values,
            {
                "input_uncached": 3000,
                "input_cached": 6000,
                "input_cache_write": 1000,
                "output": 2000,
            },
        )
        estimated = sum(
            value * expected[("gpt-6-astra", usage_class)] / 1_000_000
            for usage_class, value in accounting_values.items()
        )
        self.assertAlmostEqual(estimated, 0.1485)
        estimated_credits = sum(
            value * expected_credits[("gpt-6-astra", usage_class)] / 1_000_000
            for usage_class, value in accounting_values.items()
            if ("gpt-6-astra", usage_class) in expected_credits
        )
        self.assertAlmostEqual(estimated_credits, 3.4)

        role_points = fixture["resourceMetrics"][1]["scopeMetrics"][0]["metrics"][0][
            "histogram"
        ]["dataPoints"]
        auto_review_points = [
            point
            for point in role_points
            if any(
                attribute["key"] == "model"
                and attribute["value"]["stringValue"] == "codex-auto-review"
                for attribute in point["attributes"]
            )
        ]
        self.assertEqual(len(auto_review_points), 4)
        subagent_points = [
            point
            for point in role_points
            if any(
                attribute["key"] == "agent_role"
                and attribute["value"]["stringValue"] == "subagent"
                for attribute in point["attributes"]
            )
        ]
        self.assertEqual(len(subagent_points), 4)

    def test_gpt6_fixture_covers_accounting_role_and_unknown_model_boundaries(self) -> None:
        fixture = json.loads(
            toolkit.render_fixture(ROOT / "examples/otlp/codex-gpt6-metrics.json")
        )
        resources = fixture["resourceMetrics"]
        self.assertEqual(len(resources), 2)
        cost_resource, role_resource = resources
        for resource, namespace in (
            (cost_resource, "ai-collaboration-cost-fixture"),
            (role_resource, "ai-collaboration-role-fixture"),
        ):
            attributes = {
                item["key"]: item["value"]["stringValue"]
                for item in resource["resource"]["attributes"]
            }
            self.assertEqual(attributes["service.name"], "codex-app-server")
            self.assertEqual(attributes["service.namespace"], namespace)
            for scope in resource["scopeMetrics"]:
                for metric in scope["metrics"]:
                    self.assertEqual(metric["name"], "codex.turn.token_usage")
                    self.assertEqual(metric["unit"], "{token}")
                    self.assertEqual(metric["histogram"]["aggregationTemporality"], 1)
                    for point in metric["histogram"]["dataPoints"]:
                        bounds = point["explicitBounds"]
                        buckets = list(map(int, point["bucketCounts"]))
                        self.assertEqual(len(buckets), len(bounds) + 1)
                        self.assertEqual(sum(buckets), int(point["count"]))
                        self.assertEqual(int(point["count"]), 1)
                        expected_bucket = next(
                            (index for index, bound in enumerate(bounds) if point["sum"] <= bound),
                            len(bounds),
                        )
                        self.assertEqual(buckets[expected_bucket], 1)

        points = cost_resource["scopeMetrics"][0]["metrics"][0]["histogram"]["dataPoints"]
        tokens_by_model = {}
        for point in points:
            attributes = {
                item["key"]: item["value"]["stringValue"] for item in point["attributes"]
            }
            self.assertNotIn("agent_role", attributes)
            tokens_by_model.setdefault(attributes["model"], {})[attributes["token_type"]] = point["sum"]
        self.assertEqual(set(tokens_by_model), {"gpt-6-sol", "gpt-6.1-sol", "gpt-6-luna"})
        self.assertEqual(len(points), 18)
        rules = toolkit.yaml_load(ROOT / "config/prometheus/rules/ai-agent-cost.yml")["groups"][0]["rules"]
        for model, expected_cost, expected_credits in (
            ("gpt-6-sol", 0.0297, 0.68),
            ("gpt-6.1-sol", 0.0291, 0.665),
            ("gpt-6-luna", 0.001485, 0.034),
        ):
            with self.subTest(model=model):
                tokens = tokens_by_model[model]
                self.assertEqual(tokens["input"] + tokens["output"], tokens["total"])
                self.assertGreater(tokens["reasoning_output"], 0)
                self.assertLess(tokens["reasoning_output"], tokens["output"])
                accounting = {
                    "input_uncached": tokens["input"] - tokens["cached_input"] - tokens["cache_write_input"],
                    "input_cached": tokens["cached_input"],
                    "input_cache_write": tokens["cache_write_input"],
                    "output": tokens["output"],
                }
                self.assertEqual(accounting, {
                    "input_uncached": 3000, "input_cached": 6000,
                    "input_cache_write": 1000, "output": 2000,
                })
                self.assertEqual(sum(accounting.values()), tokens["total"])
                for record, expected_estimate, unpriced in (
                    ("ai_agent_token_price_usd_per_million", expected_cost, set()),
                    ("ai_agent_token_credit_per_million", expected_credits, {"input_cache_write"}),
                ):
                    rates = {
                        rule["labels"]["usage_class"]: float(rule["expr"].removeprefix("vector(").removesuffix(")"))
                        for rule in rules
                        if rule["record"] == record and rule["labels"]["model_id"] == model
                    }
                    self.assertEqual(set(accounting) - set(rates), unpriced)
                    self.assertAlmostEqual(
                        sum(accounting[usage_class] * rate / 1_000_000 for usage_class, rate in rates.items()),
                        expected_estimate,
                    )

        role_points = role_resource["scopeMetrics"][0]["metrics"][0]["histogram"]["dataPoints"]
        observed_roles = {}
        for point in role_points:
            attributes = {
                item["key"]: item["value"]["stringValue"] for item in point["attributes"]
            }
            self.assertEqual(attributes["token_type"], "output")
            self.assertEqual(point["sum"], 200)
            observed_roles[attributes["model"]] = attributes.get("agent_role")
        self.assertEqual(len(role_points), 7)
        self.assertEqual(observed_roles, {
            "gpt-6-sol": "subagent", "gpt-6.1-sol": "subagent",
            "gpt-6-luna": "subagent", "gpt-6.8-sol": None,
            "gpt-6.9-astra": "subagent",
            "synthetic-private/account-a": "subagent", "synthetic-private/account-b": "subagent",
        })

    def test_loki_only_indexes_approved_low_cardinality_attributes(self) -> None:
        loki = toolkit.yaml_load(ROOT / "config/loki/loki.yml")
        items = loki["limits_config"]["otlp_config"]["resource_attributes"]["attributes_config"]
        labels = next(item["attributes"] for item in items if item["action"] == "index_label")
        self.assertEqual(
            set(labels),
            {
                "service.name",
                "service.namespace",
                "deployment.environment.name",
                "ai_context.environment.profile",
            },
        )
        self.assertEqual(loki["limits_config"]["retention_period"], "336h")
        self.assertEqual(
            loki["limits_config"]["reject_old_samples_max_age"], "336h"
        )

    def test_tempo_three_configuration_uses_override_retention(self) -> None:
        tempo = toolkit.yaml_load(ROOT / "config/tempo/tempo.yml")
        self.assertNotIn("compactor", tempo)
        self.assertEqual(tempo["overrides"]["defaults"]["compaction"]["block_retention"], "336h")

    def test_fixtures_render_to_json(self) -> None:
        for path in sorted((ROOT / "examples/otlp").glob("*.json")):
            rendered = toolkit.render_fixture(path)
            json.loads(rendered)
            self.assertNotIn(b"{{", rendered)

    def test_claude_fixture_and_example_are_metrics_only_and_privacy_safe(self) -> None:
        fixture = json.loads(
            toolkit.render_fixture(
                ROOT / "examples/otlp/claude-code-token-metrics.json"
            ).decode("utf-8")
        )
        resource_metric = fixture["resourceMetrics"][0]
        resource_attributes = {
            item["key"]: next(iter(item["value"].values()))
            for item in resource_metric["resource"]["attributes"]
        }
        self.assertEqual(resource_attributes["service.name"], "claude-code")
        self.assertIn(toolkit.SENTINEL, json.dumps(fixture))

        metric = resource_metric["scopeMetrics"][0]["metrics"][0]
        self.assertEqual(metric["name"], "claude_code.token.usage")
        self.assertEqual(metric["sum"]["aggregationTemporality"], 1)
        self.assertTrue(metric["sum"]["isMonotonic"])
        points = metric["sum"]["dataPoints"]
        attribute_sets = [
            {
                item["key"]: next(iter(item["value"].values()))
                for item in point["attributes"]
            }
            for point in points
        ]
        self.assertEqual(
            {attributes["type"] for attributes in attribute_sets},
            {"input", "output", "cacheRead", "cacheCreation"},
        )
        for attributes in attribute_sets:
            self.assertEqual(attributes["query_source"], "main")
            self.assertEqual(attributes["skill.name"], "code-reviewer")
            self.assertEqual(attributes["mcp_server.name"], "custom")
            self.assertEqual(attributes["mcp_tool.name"], "custom")

        settings = json.loads(
            (ROOT / "examples/claude-code/settings.local.json.example").read_text(
                encoding="utf-8"
            )
        )["env"]
        self.assertEqual(settings["OTEL_METRICS_EXPORTER"], "otlp")
        self.assertNotIn("OTEL_LOGS_EXPORTER", settings)
        self.assertNotIn("OTEL_TRACES_EXPORTER", settings)
        self.assertEqual(settings["OTEL_METRICS_INCLUDE_SESSION_ID"], "false")
        self.assertEqual(settings["OTEL_METRICS_INCLUDE_ACCOUNT_UUID"], "false")
        for key in (
            "OTEL_LOG_USER_PROMPTS",
            "OTEL_LOG_TOOL_DETAILS",
            "OTEL_LOG_TOOL_CONTENT",
        ):
            self.assertEqual(settings[key], "0")

    def test_dashboards_and_provisioning_are_parseable(self) -> None:
        uids: set[str] = set()
        for path in sorted((ROOT / "config/grafana/dashboards").glob("*.json")):
            dashboard = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(dashboard["title"])
            self.assertTrue(dashboard["panels"])
            self.assertNotIn(dashboard["uid"], uids)
            uids.add(dashboard["uid"])
            for panel in dashboard["panels"]:
                self.assertTrue(panel.get("description"), (path.name, panel["id"]))
        datasources = toolkit.yaml_load(
            ROOT / "config/grafana/provisioning/datasources/datasources.yml"
        )
        self.assertEqual(
            {item["uid"] for item in datasources["datasources"]},
            {"prometheus", "loki", "tempo"},
        )
        by_uid = {item["uid"]: item for item in datasources["datasources"]}
        self.assertNotIn(
            "exemplarTraceIdDestinations",
            by_uid["prometheus"].get("jsonData", {}),
        )
        self.assertNotIn("serviceMap", by_uid["tempo"].get("jsonData", {}))

    def test_dashboards_are_zh_tw_first_and_keep_stable_uids(self) -> None:
        expected = {
            "ai-agent-activity.json": "ai-agent-activity",
            "ai-agent-usage.json": "ai-agent-usage",
            "antigravity-usage.json": "ai-antigravity-usage",
            "codex-auto-review.json": "ai-codex-auto-review",
            "codex-usage.json": "ai-codex-usage",
            "collector-health.json": "ai-collector-health",
            "context-attribution.json": "ai-context-attribution",
        }
        dashboard_dir = ROOT / "config/grafana/dashboards"
        self.assertEqual({path.name for path in dashboard_dir.glob("*.json")}, set(expected))
        for filename, uid in expected.items():
            dashboard = json.loads((dashboard_dir / filename).read_text(encoding="utf-8"))
            self.assertEqual(dashboard["uid"], uid)
            self.assertRegex(dashboard["title"], r"[\u4e00-\u9fff]")
            self.assertRegex(dashboard["description"], r"[\u4e00-\u9fff]")
            for panel in dashboard["panels"]:
                self.assertRegex(panel["title"], r"[\u4e00-\u9fff]", (filename, panel["id"]))
                self.assertRegex(
                    panel["description"], r"[\u4e00-\u9fff]", (filename, panel["id"])
                )

    def test_phoenix_zh_tw_annotation_rubric_is_complete(self) -> None:
        configs = toolkit.load_phoenix_annotation_configs()
        self.assertEqual(
            {config["name"] for config in configs},
            {"執行結果", "問題類型", "是否值得保留為案例", "人工判斷原因", "後續處置"},
        )
        self.assertEqual(
            {config["type"] for config in configs}, {"CATEGORICAL", "FREEFORM"}
        )

    def test_dashboard_contracts_do_not_cross_query_boundaries(self) -> None:
        rules = {
            "ai-agent-usage.json": ("ai_agent_", {"codex_", "ai_context_", "antigravity_"}),
            "ai-agent-activity.json": ("event_name", {"ai_context_", "antigravity_"}),
            "codex-auto-review.json": (
                "approval_reviewer",
                {"codex_", "ai_context_", "antigravity_"},
            ),
            "antigravity-usage.json": (
                "antigravity_",
                {"codex_", "ai_agent_", "ai_context_"},
            ),
        }
        for filename, (required, forbidden) in rules.items():
            dashboard = json.loads(
                (ROOT / "config/grafana/dashboards" / filename).read_text(
                    encoding="utf-8"
                )
            )
            expressions = "\n".join(
                target.get("expr", "")
                for panel in dashboard["panels"]
                for target in panel.get("targets", [])
            )
            self.assertIn(required, expressions, filename)
            for prefix in forbidden:
                self.assertNotIn(prefix, expressions, (filename, prefix))

        attribution = json.loads(
            (ROOT / "config/grafana/dashboards/context-attribution.json").read_text(
                encoding="utf-8"
            )
        )
        attribution_expressions = "\n".join(
            target.get("expr", "")
            for panel in attribution["panels"]
            for target in panel.get("targets", [])
        )
        attribution_text = json.dumps(attribution, ensure_ascii=False)
        for required in (
            "ai_agent_request_token_usage_total",
            "skill_id",
            "mcp_server_name",
            "ai_agent_observed_mcp_tool_response_bytes_sum",
            "ai_agent_observed_mcp_tool_response_bytes_count",
            "ai_agent_compaction",
            'content_scope="hook_tool_response"',
            'measurement_method="utf8_bytes"',
        ):
            self.assertIn(required, attribution_expressions)
        self.assertIn("不能判斷", attribution_text)
        self.assertIn("不宣稱", attribution_text)
        self.assertNotIn("ai_context_", attribution_expressions)
        self.assertNotIn("prompt.content", attribution_text)
        self.assertNotIn("tool.result", attribution_text)

        activity = json.loads(
            (ROOT / "config/grafana/dashboards/ai-agent-activity.json").read_text(
                encoding="utf-8"
            )
        )
        activity_expressions = "\n".join(
            target.get("expr", "")
            for panel in activity["panels"]
            for target in panel.get("targets", [])
        )
        self.assertIn("codex.user_prompt", activity_expressions)
        self.assertIn("trace_id", activity_expressions)
        self.assertNotIn("prompt.content", activity_expressions)
        self.assertNotIn("tool.result", activity_expressions)

        codex = json.loads(
            (ROOT / "config/grafana/dashboards/codex-usage.json").read_text(
                encoding="utf-8"
            )
        )
        codex_expressions = "\n".join(
            target.get("expr", "")
            for panel in codex["panels"]
            for target in panel.get("targets", [])
        )
        self.assertIn("codex_", codex_expressions)
        self.assertNotIn("ai_context_", codex_expressions)
        self.assertNotIn("antigravity_", codex_expressions)
        allowed_canonical = {
            "ai_agent_token_usage_total",
            "ai_agent_estimated_cost_usd_total",
            "ai_agent_token_price_usd_per_million",
            "ai_agent_provider",
            "ai_agent_product",
            "ai_agent_active_token_price_usd_per_million",
            "ai_agent_estimated_cost_usd_per_second",
            "ai_agent_accounting_sample_available",
            "ai_agent_priced_api_token_usage_per_second",
            "ai_agent_token_usage_per_second",
        }
        self.assertLessEqual(
            set(re.findall(r"\bai_agent_[a-z0-9_]+", codex_expressions)),
            allowed_canonical,
        )
        fixture_exclusion = (
            'service_namespace!~"^ai-collaboration(-cost|-role)?-fixture$"'
        )
        self.assertIn('accounting_schema="v3"', codex_expressions)
        self.assertIn(fixture_exclusion, codex_expressions)

        provider_neutral = json.loads(
            (ROOT / "config/grafana/dashboards/ai-agent-usage.json").read_text(
                encoding="utf-8"
            )
        )
        provider_neutral_expressions = "\n".join(
            target.get("expr", "")
            for panel in provider_neutral["panels"]
            for target in panel.get("targets", [])
        )
        self.assertIn('accounting_schema="v3"', provider_neutral_expressions)
        self.assertIn('agent_role=~"$agent_role"', provider_neutral_expressions)
        self.assertIn("ai_agent_estimated_credit_usage_per_second", provider_neutral_expressions)
        self.assertIn("ai_agent_unpriced_credit_token_usage_per_second", provider_neutral_expressions)
        self.assertIn(fixture_exclusion, provider_neutral_expressions)

        extension_row = next(
            panel
            for panel in provider_neutral["panels"]
            if panel["id"] == 17
        )
        prompt_size_panels = [
            panel
            for panel in extension_row["panels"]
            if panel["id"] in {25, 26, 27}
        ]
        self.assertEqual({panel["id"] for panel in prompt_size_panels}, {25, 26, 27})
        prompt_size_expressions = "\n".join(
            target["expr"]
            for panel in prompt_size_panels
            for target in panel["targets"]
        )
        self.assertIn("ai_agent_observed_user_prompt_bytes_sum", prompt_size_expressions)
        self.assertIn("ai_agent_observed_user_prompt_bytes_count", prompt_size_expressions)
        self.assertIn('content_scope="user_prompt"', prompt_size_expressions)
        self.assertIn('measurement_method="utf8_bytes"', prompt_size_expressions)
        self.assertIn("sum(increase(", prompt_size_expressions)
        self.assertIn(fixture_exclusion, prompt_size_expressions)

        for filename, dashboard in (
            ("codex-usage.json", codex),
            ("ai-agent-usage.json", provider_neutral),
        ):
            cost_stat = next(
                panel
                for panel in dashboard["panels"]
                if panel["type"] == "stat"
                and any(
                    "ai_agent_estimated_cost_usd_per_second" in target.get("expr", "")
                    for target in panel.get("targets", [])
                )
            )
            self.assertIn("所選範圍", cost_stat["title"], filename)
            self.assertNotIn("最後觀測", cost_stat["title"], filename)
            self.assertIn("公開 API", cost_stat["description"], filename)
            self.assertIn("不是", cost_stat["description"], filename)
            self.assertIn("未估價", cost_stat["description"], filename)
            cost_target = cost_stat["targets"][0]
            self.assertTrue(cost_target.get("instant"), filename)
            self.assertIn(
                "sum(sum_over_time(ai_agent_estimated_cost_usd_per_second",
                cost_target["expr"],
                filename,
            )
            self.assertIn("[$__range])) * 30", cost_target["expr"], filename)
            self.assertNotRegex(
                cost_target["expr"],
                r"sum\(ai_agent_estimated_cost_usd_total",
                filename,
            )

        antigravity = json.loads(
            (ROOT / "config/grafana/dashboards/antigravity-usage.json").read_text(
                encoding="utf-8"
            )
        )
        antigravity_expressions = "\n".join(
            target.get("expr", "")
            for panel in antigravity["panels"]
            for target in panel.get("targets", [])
        )
        self.assertIn(fixture_exclusion, antigravity_expressions)
        for filename, variable_name in (
            ("codex-usage.json", "model"),
            ("ai-agent-usage.json", "model_id"),
        ):
            dashboard = json.loads(
                (ROOT / "config/grafana/dashboards" / filename).read_text(
                    encoding="utf-8"
                )
            )
            variable = next(
                item
                for item in dashboard["templating"]["list"]
                if item["name"] == variable_name
            )
            self.assertEqual(variable["allValue"], ".+", filename)
            self.assertIn(fixture_exclusion, variable["definition"], filename)
            if filename == "ai-agent-usage.json":
                self.assertIn('accounting_schema="v3"', variable["definition"])

        role_variable = next(
            item
            for item in provider_neutral["templating"]["list"]
            if item["name"] == "agent_role"
        )
        self.assertEqual(role_variable["allValue"], ".+")
        self.assertIn('accounting_schema="v3"', role_variable["definition"])
        self.assertIn(fixture_exclusion, role_variable["definition"])

        credit_stat = next(
            panel
            for panel in provider_neutral["panels"]
            if panel["type"] == "stat"
            and any(
                "ai_agent_estimated_credit_usage_per_second" in target.get("expr", "")
                for target in panel.get("targets", [])
            )
        )
        self.assertIn("所選範圍", credit_stat["title"])
        self.assertIn("不是", credit_stat["description"])
        self.assertIn("未估價", credit_stat["description"])
        self.assertTrue(credit_stat["targets"][0].get("instant"))
        self.assertIn(
            "sum(sum_over_time(ai_agent_estimated_credit_usage_per_second",
            credit_stat["targets"][0]["expr"],
        )

        reviewer = json.loads(
            (ROOT / "config/grafana/dashboards/codex-auto-review.json").read_text(
                encoding="utf-8"
            )
        )
        reviewer_expressions = "\n".join(
            target.get("expr", "")
            for panel in reviewer["panels"]
            for target in panel.get("targets", [])
        )
        self.assertIn('agent_role="approval_reviewer"', reviewer_expressions)
        self.assertIn('accounting_schema="v3"', reviewer_expressions)
        self.assertIn("ai_agent_unpriced_api_token_usage_per_second", reviewer_expressions)
        self.assertIn("ai_agent_unpriced_credit_token_usage_per_second", reviewer_expressions)
        self.assertIn(fixture_exclusion, reviewer_expressions)
        reviewer_text = (ROOT / "config/grafana/dashboards/codex-auto-review.json").read_text(
            encoding="utf-8"
        )
        self.assertIn("不計價", reviewer_text)
        self.assertIn("unmapped", reviewer_text)

        for filename in (
            "codex-usage.json",
            "ai-agent-usage.json",
            "codex-auto-review.json",
        ):
            text = (ROOT / "config/grafana/dashboards" / filename).read_text(encoding="utf-8")
            self.assertTrue("Estimated cost" in text or "API 預估費用" in text)
            self.assertIn("公開 API", text)
            self.assertIn("不是", text)
        antigravity_text = (
            ROOT / "config/grafana/dashboards/antigravity-usage.json"
        ).read_text(encoding="utf-8")
        self.assertIn("目前不猜價", antigravity_text)
        self.assertNotIn("ai_agent_estimated_cost_usd_total", antigravity_text)

    def test_v3_price_gauges_preserve_legacy_and_bound_auto_review(self) -> None:
        legacy = toolkit.yaml_load(ROOT / "config/prometheus/rules/ai-agent-cost.yml")
        current = toolkit.yaml_load(ROOT / "config/prometheus/rules/ai-agent-interval-cost.yml")
        group = current["groups"][0]
        self.assertEqual(group["interval"], "30s")
        rules = group["rules"]
        active = [r for r in rules if r["record"].startswith("ai_agent_active_token_")]
        self.assertEqual(len(active), 77)
        self.assertFalse(any(r["labels"]["model_id"] == "unmapped" for r in active))
        old_sol = next(r for r in legacy["groups"][0]["rules"] if r["record"] == "ai_agent_token_price_usd_per_million" and r["labels"]["model_id"] == "gpt-5.6-sol" and r["labels"]["usage_class"] == "input_uncached")
        new_sol = next(r for r in active if r["record"] == "ai_agent_active_token_price_usd_per_million" and r["labels"]["model_id"] == "gpt-5.6-sol" and r["labels"]["usage_class"] == "input_uncached")
        self.assertEqual(old_sol["expr"], "vector(5)")
        self.assertTrue(new_sol["expr"].startswith("vector(5)"))
        for rule in active:
            self.assertEqual(rule["labels"]["snapshot_read_at"], "2026-12-12")
            self.assertNotIn("policy_applied_from", rule["labels"])
        credit = [r for r in rules if r["record"] == "ai_agent_estimated_credit_usage_per_second"]
        self.assertEqual(len(credit), 2)
        free = next(r for r in credit if r["labels"]["billing_status"] == "non_billable")
        self.assertIn('billing_category="auto_review"', free["expr"])
        self.assertEqual(free["labels"]["billing_scope"], "chatgpt_credits")
        self.assertNotIn("or vector(0)", json.dumps(current))
        rate = next(r for r in rules if r["record"] == "ai_agent_token_usage_per_second")
        self.assertEqual(rate["expr"], 'rate(ai_agent_token_usage_total{accounting_schema="v3"}[2m]) and on() (max(up{job="otel-collector-exported"}) == 1)')
        for rule in rules:
            for name in ("ai_agent_active_token_price_usd_per_million", "ai_agent_active_token_credit_per_million"):
                if name in rule["expr"]:
                    self.assertIn(f'({name} and (timestamp({name}) == time()))', rule["expr"])
        for mode in ("core", "evaluation", "corporate"):
            config = toolkit.yaml_load(ROOT / f"config/otel-collector/{mode}.yaml")
            initial = config["processors"]["transform/privacy_initial"]["metric_statements"]
            datapoint = next(s for s in initial if s["context"] == "datapoint")
            self.assertIn('delete_key(attributes, "billing_category")', datapoint["statements"])
            statements = config["processors"]["transform/ai_agent"]["metric_statements"]
            body = "\n".join(s for context in statements for s in context["statements"])
            mapped = next(s for s in body.splitlines() if 'set(attributes["billing_category"], "auto_review")' in s)
            self.assertIn('resource.attributes["service.name"] == "codex-app-server"', mapped)
            self.assertIn('attributes["model"] == "codex-auto-review"', mapped)
            self.assertIn('set(attributes["billing_category"], "unknown")', body)
            self.assertIn('set(attributes["billing_category"], "standard")', body)

    def test_v3_dashboard_integrals_and_explicit_legacy_rows(self) -> None:
        for filename in ("ai-agent-usage.json", "codex-usage.json", "codex-auto-review.json"):
            dashboard = json.loads((ROOT / "config/grafana/dashboards" / filename).read_text(encoding="utf-8"))
            row = next(p for p in dashboard["panels"] if p["id"] == 950)
            self.assertTrue(row["collapsed"])
            self.assertTrue(row["panels"])
            if filename == "codex-usage.json":
                samples = next(p for p in dashboard["panels"] if p["id"] == 900)
                self.assertIn('model_id=~"$model"', samples["targets"][0]["expr"])
            for panel in row["panels"]:
                expr = panel["targets"][0]["expr"]
                self.assertIn('accounting_schema="v2"', expr)
                self.assertIn("increase(", expr)
                self.assertNotIn("_per_second", expr)
            for panel in dashboard["panels"]:
                for target in panel.get("targets", []):
                    if "ai_agent_estimated_" in target.get("expr", ""):
                        self.assertIn("sum_over_time(", target["expr"])
                        self.assertTrue(target["expr"].endswith(" * 30"))
                        self.assertIn('accounting_schema="v3"', target["expr"])
        dashboard = json.loads((ROOT / "config/grafana/dashboards/ai-agent-usage.json").read_text(encoding="utf-8"))
        coverage = next(p for p in dashboard["panels"] if p["title"] == "API 估價覆蓋率")
        self.assertEqual(coverage["targets"][0]["expr"].count('agent_role=~"$agent_role"'), 2)

    def test_v3_promql_fixture_tracks_production_rules(self) -> None:
        production = toolkit.yaml_load(ROOT / "config/prometheus/rules/ai-agent-interval-cost.yml")["groups"][0]
        fixture = toolkit.yaml_load(ROOT / "tests/prometheus/v3-interval-cost.rules.yml")["groups"][0]
        expected = []
        for rule in production["rules"]:
            if rule["record"] in ("ai_agent_token_usage_total", "ai_agent_rate_card_info") or rule["record"].startswith("ai_agent_active_token_"):
                continue
            copied = dict(rule)
            # promtool time starts at Unix epoch; adoption is mapped to 120s.
            # All other production semantics
            # and labels stay identical to prevent a synthetic-only passing test.
            copied["expr"] = copied["expr"].replace("1791379281", "120")
            expected.append(copied)
        self.assertEqual(production["interval"], fixture["interval"])
        self.assertEqual(fixture["rules"], expected)

    def test_codex_fixture_preserves_metric_semantics_and_contains_privacy_inputs(self) -> None:
        root = ROOT / "fixtures/codex/0.146.1"
        metrics = json.loads(
            toolkit.render_fixture(root / "metrics.sanitized.json").decode("utf-8")
        )
        instruments = {
            metric["name"]: metric
            for resource in metrics["resourceMetrics"]
            for scope in resource["scopeMetrics"]
            for metric in scope["metrics"]
        }
        token = instruments["codex.turn.token_usage"]["histogram"]
        self.assertEqual(token["aggregationTemporality"], 1)
        self.assertIn("bucketCounts", token["dataPoints"][0])
        tool = instruments["codex.tool.call"]["sum"]
        self.assertEqual(tool["aggregationTemporality"], 1)
        self.assertTrue(tool["isMonotonic"])
        for filename in (
            "metrics.sanitized.json",
            "logs.sanitized.json",
            "traces.sanitized.json",
        ):
            self.assertIn(
                toolkit.CODEX_FIXTURE_SENTINEL,
                (root / filename).read_text(encoding="utf-8"),
            )

    def test_codex_examples_export_all_signals_without_prompt_content(self) -> None:
        for name in ("config.toml.example", "config.corporate.toml.example"):
            config = tomllib.loads((ROOT / "examples/codex" / name).read_text(encoding="utf-8"))
            otel = config["otel"]
            self.assertFalse(otel["log_user_prompt"])
            self.assertIn("otlp-http", otel["exporter"])
            self.assertIn("otlp-http", otel["trace_exporter"])
            self.assertIn("otlp-http", otel["metrics_exporter"])

    def test_feedback_bundle_example_matches_schema(self) -> None:
        schema = json.loads((ROOT / "schemas/feedback-bundle.schema.json").read_text())
        instance = json.loads((ROOT / "examples/feedback-bundle.json").read_text())
        self.assertEqual(list(Draft202012Validator(schema).iter_errors(instance)), [])

    def test_ai_context_event_example_matches_schema(self) -> None:
        schema = json.loads((ROOT / "schemas/ai-context-telemetry.schema.json").read_text())
        instance = json.loads((ROOT / "examples/ai-context-event.json").read_text())
        self.assertEqual(list(Draft202012Validator(schema).iter_errors(instance)), [])

    def test_version_and_requirement_metadata(self) -> None:
        self.assertEqual((ROOT / "VERSION").read_text().strip(), "0.2.0")
        self.assertEqual((ROOT / "requirements-dev.txt").read_text(), "-r requirements.txt\n")

    def test_corporate_resource_budget_and_no_archive(self) -> None:
        base = toolkit.yaml_load(ROOT / "compose.yaml")
        corporate = toolkit.yaml_load(ROOT / "compose.corporate.yaml")
        self.assertEqual(set(base["services"]), {"otel-collector", "prometheus", "loki", "tempo", "grafana"})
        self.assertNotIn("collector-source-data", base["volumes"])
        self.assertLessEqual(sum(int(s["mem_limit"].removesuffix("m")) for s in corporate["services"].values()), 1664)
        for service in corporate["services"].values():
            self.assertEqual(service["mem_limit"], service["memswap_limit"])
        for mode in toolkit.MODES:
            profile = toolkit.yaml_load(ROOT / f"config/otel-collector/{mode}.yaml")
            self.assertNotIn("otlphttp/source", profile["exporters"])
            self.assertFalse(any(p.endswith("/source") for p in profile["service"]["pipelines"]))
        self.assertIn("--storage.tsdb.retention.size=1GB", corporate["services"]["prometheus"]["command"])
        self.assertEqual(toolkit.yaml_load(ROOT / "config/loki/corporate.yml")["limits_config"]["retention_period"], "72h")
        self.assertEqual(toolkit.yaml_load(ROOT / "config/tempo/corporate.yml")["overrides"]["defaults"]["compaction"]["block_retention"], "72h")

    def test_cli_exposes_explicit_report_snapshot_and_persistence_options(self) -> None:
        smoke = subprocess.run(
            [sys.executable, "scripts/toolkit.py", "smoke", "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn("--persistence-check", smoke)
        self.assertIn("--report", smoke)
        snapshot = subprocess.run(
            [sys.executable, "scripts/toolkit.py", "snapshot", "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn("--output", snapshot)

    def test_reset_refuses_without_exact_confirmation(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "destructive reset refused"):
            toolkit.reset("core", None)
        with self.assertRaisesRegex(RuntimeError, "destructive reset refused"):
            toolkit.reset("core", "wrong-project")

    def test_local_env_file_is_allowed_when_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("COMPOSE_PROJECT_NAME=test-only\n", encoding="utf-8")
            (root / ".gitignore").write_text(".env\n", encoding="utf-8")
            (root / ".git").mkdir()
            with patch.object(toolkit, "ROOT", root), patch.object(subprocess, "run") as git:
                git.return_value.returncode = 1
                self.assertIsNone(toolkit._tracked_env_error())
                git.assert_called_once_with(
                    ["git", "ls-files", "--error-unmatch", ".env"], cwd=root, capture_output=True, text=True
                )
                git.return_value.returncode = 0
                self.assertIn("tracked", toolkit._tracked_env_error())

    def test_duplicate_yaml_keys_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.yaml"
            path.write_text("a: 1\na: 2\n", encoding="utf-8")
            with self.assertRaises(Exception):
                toolkit.yaml_load(path)

    def test_wrappers_are_executable_on_posix(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX executable bits are not applicable on Windows")
        for path in (ROOT / "scripts").glob("*.sh"):
            self.assertTrue(os.access(path, os.X_OK), path)


if __name__ == "__main__":
    unittest.main()
