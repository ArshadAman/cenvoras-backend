from __future__ import annotations

from typing import Any

from django.db import transaction

from crm.models import (
    CRMSettings,
    CallScript,
    CustomFieldDefinition,
    MessageTemplate,
    Pipeline,
    PipelineStage,
)

DEFAULT_TERMINOLOGY_LABELS: dict[str, str] = {
    'leads': 'Leads',
    'contacts': 'Contacts',
    'accounts': 'Companies',
    'deals': 'Deals',
    'quotes': 'Quotes',
    'invoices': 'Invoices',
    'tasks': 'Tasks',
}

INDUSTRY_TEMPLATES: dict[str, dict[str, Any]] = {
    'b2b_distribution': {
        'pipeline_name': 'Wholesale Order Pipeline',
        'terminology_labels': {
            'leads': 'Inquiries',
            'contacts': 'Dealers',
            'accounts': 'Distributors',
            'deals': 'Orders',
            'quotes': 'Rate Quotes',
            'invoices': 'GST Invoices',
            'tasks': 'Follow-ups',
        },
        'stages': [
            {'name': 'New Inquiry', 'order': 1, 'win_probability': 15, 'color': '#3B82F6'},
            {'name': 'Rate Quote Sent', 'order': 2, 'win_probability': 35, 'color': '#6366F1'},
            {'name': 'Price Negotiation', 'order': 3, 'win_probability': 60, 'color': '#F59E0B'},
            {'name': 'PO Received', 'order': 4, 'win_probability': 85, 'color': '#14B8A6'},
            {'name': 'Dispatched / Won', 'order': 5, 'win_probability': 100, 'is_won': True, 'color': '#10B981'},
            {'name': 'Order Lost', 'order': 6, 'win_probability': 0, 'is_lost': True, 'color': '#EF4444'},
        ],
        'custom_fields': [
            {'entity_type': 'account', 'key': 'credit_period_days', 'label': 'Credit Period (Days)', 'field_type': 'number', 'show_in_list': True, 'order': 1},
            {'entity_type': 'account', 'key': 'dealer_tier', 'label': 'Dealer Tier', 'field_type': 'select', 'options': ['Platinum', 'Gold', 'Silver', 'New'], 'show_in_list': True, 'order': 2},
            {'entity_type': 'contact', 'key': 'territory', 'label': 'Sales Territory', 'field_type': 'text', 'show_in_list': True, 'order': 1},
            {'entity_type': 'deal', 'key': 'payment_terms', 'label': 'Payment Terms', 'field_type': 'select', 'options': ['Advance', 'COD', 'Net 15', 'Net 30', 'Net 45'], 'show_in_list': True, 'order': 1},
            {'entity_type': 'deal', 'key': 'dispatch_mode', 'label': 'Dispatch Mode', 'field_type': 'select', 'options': ['Transport', 'Courier', 'Self Pickup', 'Own Fleet'], 'order': 2},
            {'entity_type': 'invoice', 'key': 'eway_bill_no', 'label': 'E-Way Bill No.', 'field_type': 'text', 'show_in_list': True, 'order': 1},
            {'entity_type': 'invoice', 'key': 'transporter_name', 'label': 'Transporter Name', 'field_type': 'text', 'order': 2},
        ],
        'call_script': {
            'name': 'Dealer Re-Order Follow-up Script',
            'body': 'Hi {{lead.name}}, calling from {{tenant.business_name}}. Checking if you need stock replenishment or updated wholesale rates for this week?',
            'objections': [
                {'objection': 'Stock is still available', 'rebuttal': 'No problem! When should I check back so you do not run short before your peak days?'},
                {'objection': 'Competitor quoted lower', 'rebuttal': 'Let me check if we can match on bulk slab pricing or offer faster dispatch credit terms.'},
            ],
        },
        'templates': [
            {'channel': 'whatsapp', 'name': 'Wholesale Rate Sheet', 'subject': '', 'body': 'Hi {{contact.first_name}}, sharing our latest wholesale rate sheet from {{tenant.business_name}}. Reply with quantities for a quick GST quote.'},
            {'channel': 'email', 'name': 'Rate Quotation Follow-up', 'subject': 'Wholesale Quotation - {{tenant.business_name}}', 'body': 'Hi {{contact.first_name}},\n\nPlease find attached our wholesale quotation and dispatch terms.\n\nRegards,\n{{owner.name}}'},
        ],
    },
    'real_estate': {
        'pipeline_name': 'Property Sales Pipeline',
        'terminology_labels': {
            'leads': 'Enquiries',
            'contacts': 'Buyers',
            'accounts': 'Channel Partners',
            'deals': 'Bookings',
            'quotes': 'Cost Sheets',
            'invoices': 'Tax Invoices',
            'tasks': 'Site Follow-ups',
        },
        'stages': [
            {'name': 'Site Inquiry', 'order': 1, 'win_probability': 15, 'color': '#3B82F6'},
            {'name': 'Site Visit Scheduled', 'order': 2, 'win_probability': 35, 'color': '#6366F1'},
            {'name': 'Site Visit Done', 'order': 3, 'win_probability': 55, 'color': '#8B5CF6'},
            {'name': 'Quote / BOQ Sent', 'order': 4, 'win_probability': 75, 'color': '#F59E0B'},
            {'name': 'Booking / Token', 'order': 5, 'win_probability': 90, 'color': '#14B8A6'},
            {'name': 'Agreement Signed', 'order': 6, 'win_probability': 100, 'is_won': True, 'color': '#10B981'},
            {'name': 'Closed Lost', 'order': 7, 'win_probability': 0, 'is_lost': True, 'color': '#EF4444'},
        ],
        'custom_fields': [
            {'entity_type': 'deal', 'key': 'project_name', 'label': 'Project / Property Name', 'field_type': 'text', 'show_in_list': True, 'order': 1},
            {'entity_type': 'deal', 'key': 'unit_type', 'label': 'Unit Type', 'field_type': 'select', 'options': ['2 BHK', '3 BHK', 'Villa', 'Plot', 'Commercial'], 'show_in_list': True, 'order': 2},
            {'entity_type': 'deal', 'key': 'budget_range', 'label': 'Budget Range', 'field_type': 'text', 'show_in_list': True, 'order': 3},
            {'entity_type': 'deal', 'key': 'preferred_location', 'label': 'Preferred Location', 'field_type': 'text', 'order': 4},
            {'entity_type': 'deal', 'key': 'possession_timeline', 'label': 'Possession Timeline', 'field_type': 'select', 'options': ['Immediate', '3-6 Months', '6-12 Months', '1+ Year'], 'order': 5},
        ],
        'call_script': {
            'name': 'Property Cold Call & Site Visit Script',
            'body': 'Hi {{lead.name}}, calling from {{tenant.business_name}}. Are you currently looking for residential or commercial property options in your preferred location?',
            'objections': [
                {'objection': 'Just browsing / not ready yet', 'rebuttal': 'Totally fine! Let me share our latest brochure & price sheet on WhatsApp so you have it handy.'},
                {'objection': 'Price is too high', 'rebuttal': 'We have flexible milestone payment plans and multiple unit sizes. Would a 10-minute site visit help compare options?'},
            ],
        },
        'templates': [
            {'channel': 'whatsapp', 'name': 'Site Visit Confirmation', 'subject': '', 'body': 'Hi {{contact.first_name}}, your site visit with {{tenant.business_name}} is confirmed. Looking forward to meeting you!'},
            {'channel': 'email', 'name': 'Property Brochure & BOQ Follow-up', 'subject': 'Project Details & Pricing - {{tenant.business_name}}', 'body': 'Hi {{contact.first_name}},\n\nThank you for speaking with us. Please find attached the project details and pricing.\n\nRegards,\n{{owner.name}}'},
        ],
    },
    'software_agency': {
        'pipeline_name': 'Software Agency Pipeline',
        'stages': [
            {'name': 'Discovery', 'order': 1, 'win_probability': 20, 'color': '#3B82F6'},
            {'name': 'Technical Scoping', 'order': 2, 'win_probability': 40, 'color': '#6366F1'},
            {'name': 'Proposal Sent', 'order': 3, 'win_probability': 65, 'color': '#8B5CF6'},
            {'name': 'Negotiation', 'order': 4, 'win_probability': 85, 'color': '#F59E0B'},
            {'name': 'SOW Signed', 'order': 5, 'win_probability': 100, 'is_won': True, 'color': '#10B981'},
            {'name': 'Closed Lost', 'order': 6, 'win_probability': 0, 'is_lost': True, 'color': '#EF4444'},
        ],
        'custom_fields': [
            {'entity_type': 'deal', 'key': 'tech_stack', 'label': 'Tech Stack', 'field_type': 'text', 'show_in_list': True, 'order': 1},
            {'entity_type': 'deal', 'key': 'engagement_model', 'label': 'Engagement Model', 'field_type': 'select', 'options': ['Fixed Scope', 'Time & Material', 'Dedicated Team'], 'show_in_list': True, 'order': 2},
            {'entity_type': 'deal', 'key': 'team_size', 'label': 'Estimated Team Size', 'field_type': 'number', 'order': 3},
            {'entity_type': 'deal', 'key': 'target_launch', 'label': 'Target Launch Date', 'field_type': 'date', 'order': 4},
        ],
        'call_script': {
            'name': 'Software Discovery Call Script',
            'body': 'Hi {{lead.name}}, this is {{owner.name}} from {{tenant.business_name}}. We help companies ship web and mobile products faster. Are you planning any upcoming builds or engineering upgrades?',
            'objections': [
                {'objection': 'We already have an in-house team', 'rebuttal': 'Great! Many clients use us to accelerate a specific module or mobile app without adding full-time overhead.'},
            ],
        },
        'templates': [
            {'channel': 'whatsapp', 'name': 'Discovery Call Follow-up', 'subject': '', 'body': 'Hi {{contact.first_name}}, great speaking with you! Sharing our portfolio and scoping checklist for {{deal.title}}.'},
            {'channel': 'email', 'name': 'Proposal & SOW Summary', 'subject': 'Proposal for {{deal.title}} - {{tenant.business_name}}', 'body': 'Hi {{contact.first_name}},\n\nFollowing our technical scoping call, here is the proposal link and milestone breakdown.\n\nBest,\n{{owner.name}}'},
        ],
    },
    'digital_marketing': {
        'pipeline_name': 'Retainer Sales Pipeline',
        'stages': [
            {'name': 'Audit / Discovery', 'order': 1, 'win_probability': 20, 'color': '#3B82F6'},
            {'name': 'Strategy Pitch', 'order': 2, 'win_probability': 45, 'color': '#6366F1'},
            {'name': 'Retainer Proposal', 'order': 3, 'win_probability': 70, 'color': '#F59E0B'},
            {'name': 'Contract Sent', 'order': 4, 'win_probability': 85, 'color': '#14B8A6'},
            {'name': 'Onboarded', 'order': 5, 'win_probability': 100, 'is_won': True, 'color': '#10B981'},
            {'name': 'Closed Lost', 'order': 6, 'win_probability': 0, 'is_lost': True, 'color': '#EF4444'},
        ],
        'custom_fields': [
            {'entity_type': 'deal', 'key': 'monthly_ad_spend', 'label': 'Monthly Ad Spend', 'field_type': 'currency', 'show_in_list': True, 'order': 1},
            {'entity_type': 'deal', 'key': 'primary_channels', 'label': 'Primary Channels', 'field_type': 'multiselect', 'options': ['Meta Ads', 'Google Ads', 'SEO', 'Social Media', 'Email'], 'show_in_list': True, 'order': 2},
            {'entity_type': 'deal', 'key': 'website_url', 'label': 'Website URL', 'field_type': 'url', 'order': 3},
            {'entity_type': 'deal', 'key': 'target_kpi', 'label': 'Target KPI', 'field_type': 'text', 'order': 4},
        ],
        'call_script': {
            'name': 'Marketing Agency Audit Pitch',
            'body': 'Hi {{lead.name}}, calling from {{tenant.business_name}}. We noticed growth opportunities in your ad funnels and SEO. Can I share a quick 5-minute audit?',
            'objections': [
                {'objection': 'We tried an agency before and it did not work', 'rebuttal': 'Understood — that is why we start with a transparent KPI audit and monthly milestone reporting.'},
            ],
        },
        'templates': [
            {'channel': 'whatsapp', 'name': 'Free Audit Deck', 'subject': '', 'body': 'Hi {{contact.first_name}}, here is the quick growth audit we prepared for your brand!'},
            {'channel': 'email', 'name': 'Monthly Retainer Proposal', 'subject': 'Growth Strategy & Retainer Proposal - {{tenant.business_name}}', 'body': 'Hi {{contact.first_name}},\n\nHere is our proposed monthly retainer plan and channel roadmap.\n\nRegards,\n{{owner.name}}'},
        ],
    },
    'general_b2b': {
        'pipeline_name': 'Sales Pipeline',
        'stages': [
            {'name': 'Qualification', 'order': 1, 'win_probability': 20, 'color': '#3B82F6'},
            {'name': 'Discovery', 'order': 2, 'win_probability': 40, 'color': '#6366F1'},
            {'name': 'Proposal', 'order': 3, 'win_probability': 65, 'color': '#F59E0B'},
            {'name': 'Negotiation', 'order': 4, 'win_probability': 85, 'color': '#14B8A6'},
            {'name': 'Closed Won', 'order': 5, 'win_probability': 100, 'is_won': True, 'color': '#10B981'},
            {'name': 'Closed Lost', 'order': 6, 'win_probability': 0, 'is_lost': True, 'color': '#EF4444'},
        ],
        'custom_fields': [
            {'entity_type': 'deal', 'key': 'decision_timeline', 'label': 'Decision Timeline', 'field_type': 'select', 'options': ['This Month', 'Next Quarter', '6+ Months'], 'show_in_list': True, 'order': 1},
        ],
        'call_script': {
            'name': 'General B2B Outbound Script',
            'body': 'Hi {{lead.name}}, calling from {{tenant.business_name}}. Do you have 2 minutes to discuss how we can help your team?',
            'objections': [],
        },
        'templates': [
            {'channel': 'whatsapp', 'name': 'Quick Intro', 'subject': '', 'body': 'Hi {{contact.first_name}}, thanks for connecting with {{tenant.business_name}}!'},
            {'channel': 'email', 'name': 'Follow-up Email', 'subject': 'Following up - {{tenant.business_name}}', 'body': 'Hi {{contact.first_name}},\n\nGreat speaking with you today.\n\nBest,\n{{owner.name}}'},
        ],
    },
}


def apply_industry_template(tenant, template_key: str) -> dict[str, Any]:
    """Idempotently seed Pipeline, Stages, CustomFields, Terminology, CallScript, and MessageTemplates."""
    spec = INDUSTRY_TEMPLATES[template_key]
    with transaction.atomic():
        settings_obj, _ = CRMSettings.objects.get_or_create(tenant=tenant)
        settings_obj.industry_template = template_key
        settings_obj.onboarding_completed = True
        settings_obj.terminology_labels = {
            **DEFAULT_TERMINOLOGY_LABELS,
            **spec.get('terminology_labels', {}),
        }
        settings_obj.save()

        pipeline, p_created = Pipeline.objects.get_or_create(
            tenant=tenant,
            name=spec['pipeline_name'],
            defaults={'is_default': not Pipeline.objects.filter(tenant=tenant, is_default=True).exists()},
        )
        if p_created or not pipeline.stages.exists():
            PipelineStage.objects.bulk_create([
                PipelineStage(
                    pipeline=pipeline,
                    name=s['name'],
                    order=s['order'],
                    win_probability=s['win_probability'],
                    is_won=s.get('is_won', False),
                    is_lost=s.get('is_lost', False),
                    color=s.get('color', '#3B82F6'),
                )
                for s in spec['stages']
            ])

        cf_created = 0
        for cf in spec['custom_fields']:
            _, created = CustomFieldDefinition.objects.get_or_create(
                tenant=tenant,
                entity_type=cf['entity_type'],
                key=cf['key'],
                defaults={
                    'label': cf['label'],
                    'field_type': cf['field_type'],
                    'options': cf.get('options', []),
                    'show_in_list': cf.get('show_in_list', False),
                    'order': cf.get('order', 0),
                },
            )
            if created:
                cf_created += 1

        script_spec = spec['call_script']
        CallScript.objects.get_or_create(
            tenant=tenant,
            name=script_spec['name'],
            defaults={
                'body': script_spec['body'],
                'objections': script_spec.get('objections', []),
            },
        )

        for tmpl in spec['templates']:
            MessageTemplate.objects.get_or_create(
                tenant=tenant,
                channel=tmpl['channel'],
                name=tmpl['name'],
                defaults={
                    'subject': tmpl.get('subject', ''),
                    'body': tmpl['body'],
                },
            )

    return {
        'template': template_key,
        'pipeline_id': str(pipeline.id),
        'custom_fields_created': cf_created,
        'onboarding_completed': True,
    }
