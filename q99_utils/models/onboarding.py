from pydantic import BaseModel, ConfigDict, Field, field_validator

from q99_utils.enums import DatabaseBackendEnum, IntegrationTypeEnum, SourceEnum


class OnboardingData(BaseModel):
    # An app on the app platform brings its own fields, named as the platform names them.
    model_config = ConfigDict(extra="allow")

    id: str | None = Field(default=None)
    source: SourceEnum = Field(...)
    integration_type: IntegrationTypeEnum = Field(default=None)

    api_key: str | None = Field(default=None)
    api_version: str | None = Field(default=None)
    api_base: str | None = Field(default=None)
    # Which of our model families a LiteLLM proxy serves under our names: anthropic, gemini or openai.
    model_family: str | None = Field(default=None)
    client_id: str | None = Field(default=None)
    app_id: str | None = Field(default=None)
    tenant_id: str | None = Field(default=None)
    client_secret: str | None = Field(default=None)
    tenant_name: str | None = Field(default=None)
    site_name: str | None = Field(default=None)
    site_id: str | None = Field(default=None)
    refresh_token: str | None = Field(default=None)
    token_expiry: str | None = Field(default=None)
    workspace: str | None = Field(default=None)
    url: str | None = Field(default=None)
    username: str | None = Field(default=None)
    password: str | None = Field(default=None)
    # Datawell's daily mud sync takes a login of its own
    sync_username: str | None = Field(default=None)
    sync_password: str | None = Field(default=None)
    database_name: str | None = Field(default=None)
    host: str | None = Field(default=None)
    port: str | None = Field(default=None)
    root_folders: list[str] | None = Field(default=None)
    instance_id: str | None = Field(default=None)
    partner_token: str | None = Field(default=None)
    instance_name: str | None = Field(default=None)
    database_backend: DatabaseBackendEnum | None = Field(default=None)
    mailbox_address: str | None = Field(default=None)
    zoho_org_id: str | None = Field(default=None)
    zoho_accounts_url: str | None = Field(default=None)
    mcp_url: str | None = Field(default=None)
    mcp_server_hash: str | None = Field(default=None)
    mcp_expires_at: str | None = Field(default=None)
    pubsub_topic: str | None = Field(default=None)
    pubsub_audience: str | None = Field(default=None)

    @field_validator("port", mode="before")
    @classmethod
    def _port_as_text(cls, value):
        # a port saved as a number (5432) reads as "5432"
        return str(value) if type(value) is int else value


__all__ = ["OnboardingData"]
