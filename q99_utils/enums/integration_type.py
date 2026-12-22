from enum import StrEnum


class IntegrationTypeEnum(StrEnum):
    file_system = "file_system"
    database = "database"
    chat_model = "chat_model"
    embeddings_model = "embeddings_model"
    reasoning_model = "reasoning_model"
    voice_model = "voice_model"
    bot = "bot"
    email = "email"
    idp = "idp"
    bucket = "bucket"
    quantos_bucket = "quantos_bucket"
    local_db = "local_db"
    greenapi_partner = "greenapi-partner"
    external_api = "external_api"
    sso = "sso"
    oauth_app = "oauth_app"
    mailbox = "mailbox"
    project_management = "project_management"
    erp = "erp"
    procurement = "procurement"
    hr = "hr"
    service_management = "service_management"
    crm = "crm"
    business_intelligence = "business_intelligence"
    knowledge_base = "knowledge_base"
    code_repository = "code_repository"
    spreadsheet_database = "spreadsheet_database"
    cloud_storage = "cloud_storage"
    qpu = "qpu"


__all__ = ["IntegrationTypeEnum"]
