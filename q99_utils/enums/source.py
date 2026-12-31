from enum import StrEnum


class SourceEnum(StrEnum):
    local_files = "local_files"
    sharepoint = "sharepoint"
    googledrive = "googledrive"
    databricks = "databricks"
    openai = "openai"
    postgres = "postgresql"
    mssql = "mssql"
    anthropic = "anthropic"
    gemini = "gemini"
    azure = "azure"
    s3 = "s3"
    blob = "blob"
    gcs = "gcs"
    webpages = "webpages"
    slack = "slack"
    greenapi = "greenapi"
    greenapi_partner = "greenapi-partner"
    openwells = "openwells"
    gmail = "gmail"
    outlook = "outlook"
    teams = "teams"
    smartsheet = "smartsheet"
    azure_ad = "azure_ad"
    bigquery = "bigquery"
    alamo = "alamo"
    fracttal = "fracttal"
    mirico = "mirico"
    datawell = "datawell"
    wellprod = "wellprod"
    # Quantum computers and simulators reached through MQT Core's QDMI driver.
    qdmi = "qdmi"
    ibm_quantum = "ibm_quantum"
    amazon_braket = "amazon_braket"
    # LLM sources named as litellm's providers: a client's own LiteLLM proxy, and Claude on Azure AI Foundry.
    litellm_proxy = "litellm_proxy"
    azure_ai = "azure_ai"
    # Login-only sources, kept separate from azure_ad (which owns IdP group sync)
    # so an SSO credential and a group-sync credential never share a source.
    microsoft_sso = "microsoft_sso"
    google_sso = "google_sso"
    google_oauth_app = "google_oauth_app"
    microsoft_oauth_app = "microsoft_oauth_app"
    smartsheet_archive = "smartsheet_archive"
    slack_oauth_app = "slack_oauth_app"
    # Dedicated company mailboxes whose attachments are ingested. Separate from
    # gmail/outlook, which are each user's own send-only mail.
    outlook_mailbox = "outlook_mailbox"
    gmail_mailbox = "gmail_mailbox"
    # Apps reached through the deployment's app platform (integrations.app_platform.APPS).
    oracle_fusion_erp = "oracle_fusion_erp"
    netsuite = "netsuite"
    odoo = "odoo"
    sap_ariba = "sap_ariba"
    coupa = "coupa"
    workday = "workday"
    servicenow = "servicenow"
    jira_cloud = "jira_cloud"
    airtable = "airtable"
    notion = "notion"
    github = "github"
    box = "box"
    salesforce = "salesforce"
    power_bi = "power_bi"
    notion_oauth_app = "notion_oauth_app"
    github_oauth_app = "github_oauth_app"
    box_oauth_app = "box_oauth_app"
    salesforce_oauth_app = "salesforce_oauth_app"


__all__ = ["SourceEnum"]
