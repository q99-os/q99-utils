"""The sources a deployment reaches through its app platform, and the platform's name for each."""

from q99_utils.enums.source import SourceEnum

APPS = {
    SourceEnum.oracle_fusion_erp: "@activepieces/piece-oracle-fusion-cloud-erp",
    SourceEnum.netsuite: "@activepieces/piece-netsuite",
    SourceEnum.odoo: "@activepieces/piece-odoo",
    SourceEnum.sap_ariba: "@activepieces/piece-sap-ariba",
    SourceEnum.coupa: "@activepieces/piece-coupa",
    SourceEnum.workday: "@activepieces/piece-workday",
    SourceEnum.servicenow: "@activepieces/piece-service-now",
    SourceEnum.jira_cloud: "@activepieces/piece-jira-cloud",
    SourceEnum.airtable: "@activepieces/piece-airtable",
    SourceEnum.notion: "@activepieces/piece-notion",
    SourceEnum.github: "@activepieces/piece-github",
    SourceEnum.box: "@activepieces/piece-box",
    SourceEnum.salesforce: "@activepieces/piece-salesforce",
    SourceEnum.power_bi: "@activepieces/piece-microsoft-power-bi",
}

# Connected by OAuth consent, against the company OAuth app in core.company_apps.
OAUTH_APPS = {SourceEnum.notion, SourceEnum.github, SourceEnum.box, SourceEnum.salesforce, SourceEnum.power_bi}

# Inputs sent to an action over what the agent writes: defaults that only an app admin is allowed to use.
FIXED_INPUTS = {
    (SourceEnum.jira_cloud, "search_issues"): {"sanitizeJql": False},
}


def connection_id(source: str, user_id: str | None) -> str:
    """The platform connection of a credential: one per person for a personal source, one per deployment otherwise."""
    return f"quantos-{source}-{user_id}" if user_id else f"quantos-{source}"
