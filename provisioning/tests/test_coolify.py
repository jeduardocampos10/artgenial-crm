import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from provisioning.coolify.hml_release_receipt import COMPONENTS, assemble, component_receipt, validate_receipt
from provisioning.coolify.validate_images import IMAGE_VARIABLES, validate, validate_release


PROVISIONING = Path(__file__).resolve().parents[1]
COMPOSE = PROVISIONING / "coolify" / "compose.yaml"


class CoolifyComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = COMPOSE.read_text(encoding="utf-8")

    def service_names(self):
        block = self.text.split("\nservices:\n", 1)[1].split("\nnetworks:\n", 1)[0]
        return {
            match.group(1)
            for match in re.finditer(r"^  ([a-z0-9-]+):\n", block, flags=re.MULTILINE)
        }

    def test_exact_isolated_service_set(self):
        self.assertEqual(
            self.service_names(),
            {
                "postgres", "redis", "rabbitmq", "clickhouse", "evo-auth",
                "evo-auth-sidekiq", "evo-crm", "evo-crm-sidekiq", "evo-core",
                "evo-processor", "evo-bot-runtime", "evolution-api", "evo-flow",
                "evo-frontend", "crm-schema-init", "auth-migration-init", "flow-db-init",
                "processor-migration-init", "flow-migration-init",
            },
        )

    def test_crm_and_evolution_share_the_canonical_admin_secret(self):
        crm = self.text.split("\n  evo-crm:\n", 1)[1].split("\n  evo-crm-sidekiq:\n", 1)[0]
        sidekiq = self.text.split("\n  evo-crm-sidekiq:\n", 1)[1].split("\n  evo-core:\n", 1)[0]
        evolution = self.text.split("\n  evolution-api:\n", 1)[1].split("\n  evo-flow:\n", 1)[0]

        for service in (crm, sidekiq):
            environment = service.split("\n    environment:\n", 1)[1].split("\n    entrypoint:", 1)[0]
            self.assertRegex(environment, r"(?m)^      EVOLUTION_API_URL: http://evolution-api:8080$")
            self.assertRegex(
                environment,
                r"(?m)^      EVOLUTION_ADMIN_SECRET: \$\{EVOLUTION_ADMIN_SECRET:\?\}$",
            )
            self.assertNotRegex(environment, r"(?m)^      EVOLUTION_API_KEY:")
        evolution_environment = evolution.split("\n    environment:\n", 1)[1].split("\n    volumes:", 1)[0]
        self.assertRegex(
            evolution_environment,
            r"(?m)^      AUTHENTICATION_API_KEY: \$\{EVOLUTION_ADMIN_SECRET:\?\}$",
        )
        self.assertIn("http://127.0.0.1:8080/license/status", evolution)
        self.assertIn("JSON.parse(b).status!=='active'", evolution)
        self.assertNotIn("http://127.0.0.1:8080/'", evolution)

    def test_never_publishes_host_ports_or_embeds_ingress(self):
        self.assertNotRegex(self.text, r"(?m)^\s+ports:\s*$")
        self.assertNotRegex(self.text.lower(), r"(?m)^\s+caddy:\s*$")
        self.assertNotRegex(self.text.lower(), r"(?m)^\s+traefik:\s*$")
        self.assertNotRegex(self.text.lower(), r"(?m)^\s+mailhog:\s*$")

    def test_no_global_or_external_namespaces(self):
        self.assertNotRegex(self.text, r"(?m)^name:\s")
        self.assertNotRegex(self.text, r"(?m)^\s+external:\s*true\s*$")
        self.assertNotIn("container_name:", self.text)

    def test_no_runtime_secret_files_or_known_development_defaults(self):
        self.assertNotIn("env_file:", self.text)
        for forbidden in (
            "evoai_dev_password", "evoai_redis_pass", "evoflow-dev-key",
            "CLICKHOUSE_PASSWORD: password", ":-password", ":-postgres",
        ):
            self.assertNotIn(forbidden, self.text)

    def test_required_runtime_values_fail_closed(self):
        required = {
            "INSTALLATION_KEY", "INSTALLATION_NAME", "FRONTEND_HOST", "ADMIN_NAME",
            "ADMIN_EMAIL", "POSTGRES_DATABASE", "POSTGRES_USERNAME", "POSTGRES_PASSWORD",
            "FLOW_DATABASE", "REDIS_PASSWORD", "RABBITMQ_DEFAULT_USER",
            "RABBITMQ_DEFAULT_PASS", "CLICKHOUSE_DATABASE", "CLICKHOUSE_USERNAME",
            "CLICKHOUSE_PASSWORD", "JWT_SECRET_KEY", "SECRET_KEY_BASE", "ENCRYPTION_KEY",
            "DOORKEEPER_JWT_SECRET_KEY", "BOT_RUNTIME_SECRET", "EVOAI_CRM_API_TOKEN",
            "AUTH_APIKEY_INTEGRATION_LOCAL", "EVOLUTION_ADMIN_SECRET",
            "EVOLUTION_WEBHOOK_SECRET", "SMTP_ADDRESS", "SMTP_PORT", "SMTP_USERNAME",
            "SMTP_PASSWORD", "MAILER_SENDER_EMAIL", "FRONTEND_URL", "BACKEND_URL",
            "AUTH_SERVICE_URL", "CORS_ORIGINS", "API_URL", "APP_URL",
            "MEDIA_HOST_ALLOWLIST", "VITE_API_URL", "VITE_AUTH_API_URL", "VITE_WS_URL",
            "VITE_EVOAI_API_URL", "VITE_AGENT_PROCESSOR_URL", "VITE_EVOFLOW_API_URL",
            *IMAGE_VARIABLES,
        }
        for key in required:
            self.assertIn("${" + key + ":?}", self.text, key)

    def test_bootstrap_password_is_optional_only_after_first_bootstrap(self):
        self.assertEqual(self.text.count("${ADMIN_BOOTSTRAP_PASSWORD:-}"), 1)
        self.assertIn("/opt/artgenial/bootstrap_auth.rb", self.text)
        self.assertIn("/opt/artgenial/bootstrap_base.rb", self.text)
        self.assertNotIn("bootstrap_auth.rb:/opt/artgenial/bootstrap_auth.rb:ro", self.text)
        self.assertNotIn("bootstrap_base.rb:/opt/artgenial/bootstrap_base.rb:ro", self.text)

    def test_only_six_public_services_are_exposed_to_coolify_proxy(self):
        exposed = set()
        current = None
        in_services = False
        for line in self.text.splitlines():
            if line == "services:":
                in_services = True
                continue
            if line == "networks:":
                break
            if in_services:
                match = re.match(r"^  ([a-z0-9-]+):$", line)
                if match:
                    current = match.group(1)
                elif current and re.match(r"^    expose:", line):
                    exposed.add(current)
        self.assertEqual(exposed, {"evo-frontend", "evo-crm", "evo-auth", "evo-core", "evo-processor", "evo-flow"})

    def test_persistent_inventory_is_explicit_and_private(self):
        volume_block = self.text.split("\nvolumes:\n", 1)[1]
        volumes = {
            match.group(1)
            for match in re.finditer(r"^  ([a-z0-9_]+): \{\}$", volume_block, flags=re.MULTILINE)
        }
        self.assertEqual(
            volumes,
            {
                "postgres_data", "redis_data", "rabbitmq_data", "clickhouse_data",
                "auth_storage", "crm_storage", "crm_cache", "processor_logs",
                "evolution_instances",
            },
        )

    def test_frameworks_run_with_hardened_staging_semantics(self):
        self.assertIn("RAILS_ENV: production", self.text)
        self.assertIn("NODE_ENV: production", self.text)
        self.assertIn("VITE_APP_ENV: staging", self.text)
        self.assertIn('DEBUG: "false"', self.text)
        self.assertIn('EVO_FLOW_ALLOW_INSECURE: "false"', self.text)
        self.assertNotIn("image: clickhouse/clickhouse-server:latest", self.text)
        self.assertIn('TELEMETRY_ENABLED: "false"', self.text)
        self.assertNotRegex(self.text, r"(?m)^\s+TELEMETRY:\s")
        self.assertIn("SERVICE_ROLE: sidekiq", self.text)

    def test_schema_migrations_are_one_shot_except_for_the_crm_web_owner(self):
        for dependency in (
            "crm-schema-init: {condition: service_completed_successfully}",
            "auth-migration-init: {condition: service_completed_successfully}",
            "flow-db-init: {condition: service_completed_successfully}",
            "processor-migration-init: {condition: service_completed_successfully}",
            "flow-migration-init: {condition: service_completed_successfully}",
        ):
            self.assertIn(dependency, self.text)
        self.assertNotIn("auth-migration-stamp", self.text)
        self.assertNotIn("mark_auth_migrations.rb:/opt/artgenial/mark_auth_migrations.rb:ro", self.text)
        self.assertNotIn("prepare-shared-schema.sh:/opt/artgenial/prepare-shared-schema.sh:ro", self.text)
        self.assertIn("/opt/artgenial/mark_auth_migrations.rb", self.text)
        self.assertIn("/opt/artgenial/prepare-shared-schema.sh", self.text)
        self.assertIn("SELECT 1 FROM pg_database", self.text)
        self.assertEqual(self.text.count('restart: "no"'), 5)
        self.assertEqual(self.text.count("exclude_from_hc: true"), 5)

        auth = self.text.split("\n  evo-auth:\n", 1)[1].split("\n  evo-auth-sidekiq:\n", 1)[0]
        processor = self.text.split("\n  evo-processor:\n", 1)[1].split("\n  evo-bot-runtime:\n", 1)[0]
        flow = self.text.split("\n  evo-flow:\n", 1)[1].split("\n  evo-frontend:\n", 1)[0]
        crm = self.text.split("\n  evo-crm:\n", 1)[1].split("\n  evo-crm-sidekiq:\n", 1)[0]
        self.assertNotIn("db:migrate", auth)
        self.assertNotIn("alembic upgrade", processor)
        self.assertNotIn("migration:run", flow)
        self.assertIn('RUN_MIGRATIONS: "true"', crm)
        self.assertEqual(len(re.findall(r'(?m)^      RUN_MIGRATIONS: "true"$', self.text)), 1)
        self.assertIn('FLOW_RUN_MIGRATIONS: "true"', self.text)
        self.assertIn('FLOW_RUN_MIGRATIONS: "false"', flow)
        flow_entrypoint = (PROVISIONING / "commercial" / "flow-entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn('if [ "${FLOW_RUN_MIGRATIONS:-false}" = "true" ]; then', flow_entrypoint)
        self.assertLess(
            flow_entrypoint.index('FLOW_RUN_MIGRATIONS'),
            flow_entrypoint.index('node_modules/.bin/typeorm migration:run'),
        )
        self.assertEqual(flow_entrypoint.count('node_modules/.bin/typeorm migration:run'), 1)

        stamp = (PROVISIONING / "commercial" / "mark_auth_migrations.rb").read_text(encoding="utf-8")
        self.assertIn("Auth migration stamp skipped for existing installation", stamp)
        self.assertIn('connection.select_value("SELECT to_regclass(\'public.users\')")', stamp)
        self.assertIn("Auth migration stamp skipped: Auth tables are absent; db:migrate will create them", stamp)
        self.assertIn("if User.exists?", stamp)
        self.assertIn("ActiveRecord::SchemaMigration.new(connection)", stamp)
        self.assertNotIn("connection.schema_migration", stamp)

    def test_all_auth_migration_entrypoints_use_rails_71_schema_migration_api(self):
        repository_root = PROVISIONING.parent
        sources = {
            "migration stamp": (PROVISIONING / "commercial" / "mark_auth_migrations.rb").read_text(encoding="utf-8"),
            "Makefile": (repository_root / "Makefile").read_text(encoding="utf-8"),
            "setup.sh": (repository_root / "setup.sh").read_text(encoding="utf-8"),
        }
        for name, source in sources.items():
            with self.subTest(source=name):
                self.assertIn("ActiveRecord::SchemaMigration.new(", source)
                self.assertNotIn("connection.schema_migration", source)

    def test_coolify_critical_startup_assets_do_not_depend_on_bind_mounts(self):
        self.assertNotIn("prepare-shared-schema.sh:/opt/artgenial/prepare-shared-schema.sh:ro", self.text)
        for forbidden in (
            "bootstrap_auth.rb:/opt/artgenial/bootstrap_auth.rb:ro",
            "bootstrap_base.rb:/opt/artgenial/bootstrap_base.rb:ro",
            "processor-entrypoint.sh:/opt/artgenial/processor-entrypoint.sh:ro",
            "bot-entrypoint.sh:/opt/artgenial/bot-entrypoint.sh:ro",
            "flow-entrypoint.sh:/opt/artgenial/flow-entrypoint.sh:ro",
        ):
            self.assertNotIn(forbidden, self.text)

    def test_crm_bootstrap_uses_shell_available_in_alpine_runtime(self):
        crm = self.text.split("\n  evo-crm:\n", 1)[1].split("\n  evo-crm-sidekiq:\n", 1)[0]
        self.assertIn("    command:\n      - sh\n      - -c\n", crm)
        self.assertNotIn("      - bash\n", crm)
        self.assertIn("exec bundle exec rails s -p 3000 -b 0.0.0.0", crm)

    def test_evolution_prisma_receives_runtime_database_url(self):
        self.assertIn("SERVER_TYPE: http", self.text)
        self.assertIn("DATABASE_CONNECTION_URI: postgresql://", self.text)
        self.assertIn("DATABASE_URL: postgresql://", self.text)
        self.assertIn("rm -f .env", self.text)
        self.assertIn("cat > prisma.config.ts <<'PRISMA_CONFIG'", self.text)
        self.assertIn("datasource: { url: env('DATABASE_CONNECTION_URI') }", self.text)
        self.assertIn(". ./Docker/scripts/deploy_database.sh", self.text)

    def test_final_coolify_topology_never_builds_on_the_server(self):
        self.assertNotRegex(self.text, r"(?m)^\s+build:\s*(?:$|\{)")
        self.assertNotIn("context:", self.text)

    def test_compose_has_no_repository_file_bind_mounts(self):
        volume_lines = re.findall(r"(?m)^\s+-?\s*[^#\n]*:/[^#\n]*$", self.text)
        self.assertFalse(
            [line for line in volume_lines if "./" in line or "/provisioning/" in line],
            "repository files must be embedded in immutable images",
        )
        self.assertNotIn("./provisioning/", self.text)

    def test_required_embedded_asset_paths_are_used(self):
        for path in (
            "/opt/artgenial/prepare-shared-schema.sh",
            "/opt/artgenial/mark_auth_migrations.rb",
            "/opt/artgenial/bootstrap_auth.rb",
            "/opt/artgenial/bootstrap_base.rb",
            "/opt/artgenial/processor-entrypoint.sh",
            "/opt/artgenial/bot-entrypoint.sh",
            "/opt/artgenial/flow-entrypoint.sh",
        ):
            self.assertIn(path, self.text)

    def test_root_image_contexts_embed_required_assets(self):
        preparer = PROVISIONING / "coolify" / "prepare-hml-image-context.sh"
        expected = {
            "auth": ("mark_auth_migrations.rb", "bootstrap_auth.rb"),
            "crm": ("prepare-shared-schema.sh", "bootstrap_base.rb"),
            "processor": ("processor-entrypoint.sh",),
            "bot-runtime": ("bot-entrypoint.sh",),
            "flow": ("flow-entrypoint.sh",),
            "frontend": (),
            "core": (),
            "evolution-api": (),
        }
        with tempfile.TemporaryDirectory() as temporary:
            for component, assets in expected.items():
                context = Path(temporary) / component
                context.mkdir()
                source_dockerfile = context / ("docker/Dockerfile" if component == "crm" else "Dockerfile")
                source_dockerfile.parent.mkdir(parents=True, exist_ok=True)
                source_dockerfile.write_text("FROM scratch\n", encoding="utf-8")
                subprocess.run(
                    ["sh", str(preparer), component, str(context), str(source_dockerfile)],
                    check=True,
                    cwd=PROVISIONING.parent,
                )
                dockerfile = (context / "Dockerfile.hml").read_text(encoding="utf-8")
                for asset in assets:
                    embedded = context / ".artgenial" / asset
                    source_dir = "coolify" if asset == "prepare-shared-schema.sh" else "commercial"
                    source = PROVISIONING / source_dir / asset
                    self.assertEqual(embedded.read_bytes(), source.read_bytes())
                    self.assertIn(asset, dockerfile)
                if component == "crm":
                    self.assertNotIn("USER app", dockerfile)
                if not assets:
                    self.assertFalse((context / ".artgenial").exists())

    def test_web_workers_and_one_shots_reuse_the_same_images(self):
        self.assertEqual(self.text.count("image: ${CRM_IMAGE:?}"), 3)
        self.assertEqual(self.text.count("image: ${AUTH_IMAGE:?}"), 3)
        self.assertEqual(self.text.count("image: ${PROCESSOR_IMAGE:?}"), 2)
        self.assertEqual(self.text.count("image: ${FLOW_IMAGE:?}"), 2)
        for variable in set(IMAGE_VARIABLES) - {"CRM_IMAGE", "AUTH_IMAGE", "PROCESSOR_IMAGE", "FLOW_IMAGE"}:
            self.assertEqual(self.text.count(f"image: ${{{variable}:?}}"), 1, variable)

    def test_cpu_limits_never_exceed_one_core(self):
        limits = [float(value) for value in re.findall(r"(?m)^\s+cpus:\s*([0-9.]+)$", self.text)]
        self.assertTrue(limits)
        self.assertLessEqual(max(limits), 1.0)
        self.assertIn(0.25, limits)
        self.assertIn(0.5, limits)

    def test_homologation_ci_attests_and_assembles_release_receipt(self):
        workflow = (PROVISIONING.parent / ".github" / "workflows" / "hml-publish.yml").read_text(encoding="utf-8")
        publish = workflow.split("  publish:\n", 1)[1].split("\n  assemble-receipt:\n", 1)[0]
        self.assertIn("id: build", publish)
        self.assertIn("id-token: write", publish)
        self.assertIn("attestations: write", publish)
        self.assertIn("artifact-metadata: write", publish)
        self.assertIn("uses: actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6", publish)
        self.assertIn("subject-name: ghcr.io/jeduardocampos10/artgenial-hml-${{ matrix.component }}", publish)
        self.assertIn("subject-digest: ${{ steps.build.outputs.digest }}", publish)
        self.assertIn("push-to-registry: true", publish)
        self.assertLess(publish.index("id: build"), publish.index("id: attest"))
        self.assertLess(publish.index("id: attest"), publish.index("Create component release receipt"))
        self.assertIn("ATTESTATION_ID: ${{ steps.attest.outputs.attestation-id }}", publish)
        self.assertIn("ATTESTATION_URL: ${{ steps.attest.outputs.attestation-url }}", publish)
        self.assertIn("name: hml-component-receipt-${{ matrix.component }}", publish)
        assembly = workflow.split("  assemble-receipt:\n", 1)[1]
        self.assertIn("needs: publish", assembly)
        self.assertIn("pattern: hml-component-receipt-*", assembly)
        self.assertIn('test "$#" -eq 8', assembly)
        self.assertIn("name: hml-release-receipt", assembly)

    def release_receipt(self):
        digest = "a" * 64
        source = {"commit": "b" * 40, "run_id": "123", "run_attempt": "1"}
        components = [
            component_receipt(
                component=component,
                digest=f"sha256:{digest}",
                attestation_id=str(index + 1),
                attestation_url=(
                    f"https://github.com/jeduardocampos10/artgenial-crm/attestations/{index + 1}"
                ),
                **source,
            )
            for index, component in enumerate(COMPONENTS)
        ]
        return assemble(components)

    def test_release_receipt_binds_all_eight_image_variables(self):
        receipt = self.release_receipt()
        values = {image["variable"]: image["reference"] for image in receipt["images"]}
        self.assertEqual(validate_receipt(receipt), [])
        self.assertEqual(validate_release(values, receipt), [])
        values["CRM_IMAGE"] = values["FLOW_IMAGE"]
        self.assertTrue(validate_release(values, receipt))

    def test_release_receipt_rejects_missing_duplicate_or_wrong_source(self):
        receipt = self.release_receipt()
        receipt["images"].pop()
        self.assertTrue(validate_receipt(receipt))
        receipt = self.release_receipt()
        receipt["images"].append(receipt["images"][0])
        self.assertTrue(validate_receipt(receipt))
        receipt = self.release_receipt()
        receipt["source"]["ref"] = "refs/heads/main"
        self.assertTrue(validate_receipt(receipt))

    def test_image_validator_accepts_only_digest_pinned_images(self):
        digest = "a" * 64
        valid = {
            variable: f"ghcr.io/jeduardocampos10/artgenial-hml-{variable.lower().replace('_image', '').replace('_', '-')}@sha256:{digest}"
            for variable in IMAGE_VARIABLES
        }
        self.assertEqual(validate(valid), [])
        valid["CRM_IMAGE"] = "ghcr.io/jeduardocampos10/artgenial-hml-crm:develop"
        self.assertEqual(len(validate(valid)), 1)
        valid["CRM_IMAGE"] = "ghcr.io/jeduardocampos10/artgenial-hml-crm:" + ("b" * 40)
        self.assertEqual(len(validate(valid)), 1)
        valid["CRM_IMAGE"] = f"ghcr.io/jeduardocampos10/artgenial-hml-flow@sha256:{digest}"
        self.assertEqual(len(validate(valid)), 1)

    def test_data_services_remain_private(self):
        for service in ("postgres", "redis", "rabbitmq", "clickhouse"):
            block = self.text.split(f"  {service}:\n", 1)[1].split("\n  ", 1)[0]
            self.assertNotIn("ports:", block, service)
            self.assertNotIn("expose:", block, service)
        self.assertIn("networks: [private]", self.text)


if __name__ == "__main__":
    unittest.main()
