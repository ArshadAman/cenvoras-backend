from django.contrib import admin

from .models import (
    Account,
    ActivityLog,
    CRMSettings,
    CallScript,
    Contact,
    CustomFieldDefinition,
    Deal,
    ImportJob,
    MessageTemplate,
    Pipeline,
    PipelineStage,
    Task,
    WebForm,
)

admin.site.register([
    CRMSettings,
    CustomFieldDefinition,
    Account,
    Contact,
    Pipeline,
    PipelineStage,
    Deal,
    Task,
    ActivityLog,
    CallScript,
    MessageTemplate,
    WebForm,
    ImportJob,
])
