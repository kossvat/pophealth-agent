# infra

Phase 2: AWS deployment.

Planned layout (Terraform):

- `main.tf`: Lambda (container image with the agent), API Gateway HTTP API in front
- `s3.tf`: raw-data bucket for Synthea CSVs, lifecycle rules
- `secrets.tf`: Secrets Manager entries for Anthropic and Snowflake credentials
- `iam.tf`: least-privilege execution role

Until then the agent runs locally via the `pophealth` CLI.
