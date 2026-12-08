from django.contrib import admin

from .models import (
    Account,
    CRMSettings,
    Contact,
    CustomFieldDefinition,
    Deal,
    Pipeline,
    PipelineStage,
)

admin.site.register([
    CRMSettings,
    CustomFieldDefinition,
    Account,
    Contact,
    Pipeline,
    PipelineStage,
    Deal,
])
