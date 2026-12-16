from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.cache import get_cached_pipelines
from crm.models import (
    Account,
    ActivityLog,
    Contact,
    Deal,
    Pipeline,
    PipelineStage,
    normalize_phone,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_pipeline import (
    ConvertLeadSerializer,
    DealSerializer,
    MoveDealStageSerializer,
    PipelineSerializer,
    PipelineStageSerializer,
)
from lead_ops.models import Lead
from lead_ops.permissions import get_active_tenant, is_admin_or_hr


def _split_name(full_name: str) -> tuple[str, str]:
    parts = (full_name or '').strip().split(None, 1)
    if not parts:
        return ('Lead', '')
    return (parts[0][:100], parts[1][:100] if len(parts) > 1 else '')


class PipelineViewSet(viewsets.ModelViewSet):
    serializer_class = PipelineSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        return Pipeline.objects.filter(tenant=tenant, is_active=True).prefetch_related('stages')

    def list(self, request, *args, **kwargs):
        tenant = get_active_tenant(request.user)
        return Response(get_cached_pipelines(tenant.id))

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        pipeline = serializer.save(tenant=tenant)
        if not pipeline.stages.exists():
            PipelineStage.objects.bulk_create([
                PipelineStage(pipeline=pipeline, name='Qualification', order=1, win_probability=20, color='#3B82F6'),
                PipelineStage(pipeline=pipeline, name='Proposal', order=2, win_probability=50, color='#8B5CF6'),
                PipelineStage(pipeline=pipeline, name='Negotiation', order=3, win_probability=75, color='#F59E0B'),
                PipelineStage(pipeline=pipeline, name='Closed Won', order=4, win_probability=100, is_won=True, color='#10B981'),
                PipelineStage(pipeline=pipeline, name='Closed Lost', order=5, win_probability=0, is_lost=True, color='#EF4444'),
            ])

    @action(detail=True, methods=['post'])
    def stages(self, request, pk=None):
        pipeline = self.get_object()
        stages_data = request.data if isinstance(request.data, list) else request.data.get('stages', [])
        if not isinstance(stages_data, list) or not stages_data:
            raise ValidationError({'stages': 'Provide a non-empty list of stage definitions.'})

        created_or_updated = []
        with transaction.atomic():
            for idx, item in enumerate(stages_data, start=1):
                stage_id = item.get('id')
                ser = PipelineStageSerializer(data=item)
                ser.is_valid(raise_exception=True)
                data = dict(ser.validated_data)
                data.setdefault('order', idx)
                if stage_id:
                    stage = get_object_or_404(PipelineStage, id=stage_id, pipeline=pipeline)
                    for k, v in data.items():
                        setattr(stage, k, v)
                    stage.save()
                else:
                    stage = PipelineStage.objects.create(pipeline=pipeline, **data)
                created_or_updated.append(PipelineStageSerializer(stage).data)

        return Response(created_or_updated, status=status.HTTP_200_OK)


class DealViewSet(viewsets.ModelViewSet):
    serializer_class = DealSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = (
            Deal.objects.filter(tenant=tenant, is_deleted=False)
            .select_related(
                'pipeline',
                'stage',
                'account',
                'primary_contact',
                'owner',
                'assigned_employee',
            )
        )
        params = self.request.query_params
        if params.get('pipeline'):
            qs = qs.filter(pipeline_id=params['pipeline'])
        if params.get('stage'):
            qs = qs.filter(stage_id=params['stage'])
        if params.get('status'):
            qs = qs.filter(status=params['status'])
        if params.get('owner'):
            qs = qs.filter(owner_id=params['owner'])
        search = (params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(title__icontains=search)
                | Q(account__name__icontains=search)
                | Q(primary_contact__first_name__icontains=search)
                | Q(primary_contact__last_name__icontains=search)
            )
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        owner = serializer.validated_data.get('owner') or self.request.user
        serializer.save(tenant=tenant, owner=owner)

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.save(update_fields=['is_deleted', 'updated_at'])

    @action(detail=True, methods=['post'], url_path='move-stage')
    def move_stage(self, request, pk=None):
        ser = MoveDealStageSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)
        is_privileged = is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'

        with transaction.atomic():
            deal = get_object_or_404(
                Deal.objects.select_for_update().select_related('stage'),
                id=pk,
                tenant=tenant,
                is_deleted=False,
            )
            if deal.is_locked and not is_privileged:
                raise PermissionDenied('This deal is locked by a manager.')

            target_stage = get_object_or_404(
                PipelineStage,
                id=ser.validated_data['stage_id'],
                pipeline_id=deal.pipeline_id,
            )
            lost_reason = (ser.validated_data.get('lost_reason') or '').strip()
            if target_stage.is_lost and not lost_reason:
                raise ValidationError({'lost_reason': 'Lost reason is required when moving to a Lost stage.'})

            prev_stage_name = deal.stage.name
            now = timezone.now()
            deal.stage = target_stage
            deal.stage_entered_at = now
            deal.last_activity_at = now
            deal.is_rotten = False

            if target_stage.is_won:
                deal.status = 'won'
                deal.closed_at = now
                deal.lost_reason = ''
            elif target_stage.is_lost:
                deal.status = 'lost'
                deal.closed_at = now
                deal.lost_reason = lost_reason
            else:
                deal.status = 'open'
                deal.closed_at = None
                deal.lost_reason = ''

            deal.save()

            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='stage_change',
                subject=f"Stage moved: {prev_stage_name} -> {target_stage.name}",
                body=lost_reason,
                metadata={'from_stage': prev_stage_name, 'to_stage': target_stage.name},
                deal=deal,
                contact=deal.primary_contact,
                account=deal.account,
            )

            if prev_stage_name != target_stage.name:
                from crm.tasks_meta import sync_deal_stage_to_meta_task

                _deal_id = str(deal.id)
                _prev = prev_stage_name
                _next = target_stage.name
                transaction.on_commit(
                    lambda: sync_deal_stage_to_meta_task.delay(_deal_id, _prev, _next)
                )

        return Response(DealSerializer(deal, context={'request': request}).data, status=status.HTTP_200_OK)


class ConvertLeadAPIView(APIView):
    permission_classes = [IsCRMTenantMember]

    def post(self, request, lead_id):
        ser = ConvertLeadSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        tenant = get_active_tenant(request.user)

        with transaction.atomic():
            lead = get_object_or_404(
                Lead.objects.select_for_update(),
                id=lead_id,
                campaign__group__tenant=tenant,
            )

            account = None
            account_name = (data.get('account_name') or lead.company or '').strip()
            if data.get('create_account') and account_name:
                account = Account.objects.filter(
                    tenant=tenant,
                    name__iexact=account_name,
                    is_deleted=False,
                ).first()
                if not account:
                    account = Account.objects.create(
                        tenant=tenant,
                        name=account_name,
                        owner=request.user,
                    )

            contact = Contact.objects.filter(lead_origin=lead, tenant=tenant, is_deleted=False).first()
            if not contact:
                norm_phone = normalize_phone(lead.phone or '')
                if norm_phone:
                    contact = Contact.objects.filter(
                        tenant=tenant,
                        normalized_phone=norm_phone,
                        is_deleted=False,
                    ).first()
                if not contact and lead.email:
                    contact = Contact.objects.filter(
                        tenant=tenant,
                        email__iexact=lead.email,
                        is_deleted=False,
                    ).first()

            meta_ads_ctx = None
            if (lead.source == 'meta_ads') or (isinstance(lead.metadata, dict) and lead.metadata.get('source') == 'meta_ads'):
                meta_ads_ctx = {
                    k: v
                    for k, v in (lead.metadata or {}).items()
                    if k in ('source', 'page_id', 'leadgen_id', 'form_id', 'ad_id', 'ad_name', 'campaign_id', 'campaign_name')
                }

            if not contact:
                first_name, last_name = _split_name(lead.name)
                contact = Contact.objects.create(
                    tenant=tenant,
                    account=account,
                    lead_origin=lead,
                    first_name=first_name,
                    last_name=last_name,
                    email=lead.email or '',
                    phone=lead.phone or '',
                    source=lead.source or 'lead_ops',
                    custom_data={'meta_ads': meta_ads_ctx} if meta_ads_ctx else {},
                    owner=request.user,
                )
            else:
                changed = []
                if account and not contact.account_id:
                    contact.account = account
                    changed.append('account')
                if meta_ads_ctx:
                    cd = dict(contact.custom_data or {})
                    cd['meta_ads'] = meta_ads_ctx
                    contact.custom_data = cd
                    changed.append('custom_data')
                if changed:
                    contact.save(update_fields=[*changed, 'updated_at'])

            deal = None
            if data.get('create_deal'):
                pipeline = None
                if data.get('pipeline_id'):
                    pipeline = get_object_or_404(Pipeline, id=data['pipeline_id'], tenant=tenant, is_active=True)
                else:
                    pipeline = Pipeline.objects.filter(tenant=tenant, is_active=True).order_by('-is_default', 'created_at').first()
                if not pipeline:
                    raise ValidationError({'pipeline_id': 'No active pipeline found. Create a pipeline or apply an industry template first.'})

                first_stage = pipeline.stages.filter(is_won=False, is_lost=False).order_by('order').first()
                if not first_stage:
                    first_stage = pipeline.stages.order_by('order').first()
                if not first_stage:
                    raise ValidationError({'pipeline_id': 'Selected pipeline has no stages.'})

                deal_title = (data.get('deal_title') or f"{account_name or contact.first_name} Deal").strip()
                deal = Deal.objects.create(
                    tenant=tenant,
                    pipeline=pipeline,
                    stage=first_stage,
                    account=account,
                    primary_contact=contact,
                    lead_origin=lead,
                    title=deal_title[:200],
                    value=data.get('deal_value') or 0,
                    owner=request.user,
                    source=lead.source or 'lead_ops',
                    custom_data={'meta_ads': meta_ads_ctx} if meta_ads_ctx else {},
                )

            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='system',
                subject=f"Converted lead '{lead.name}' to CRM",
                lead=lead,
                contact=contact,
                account=account,
                deal=deal,
            )

        return Response(
            {
                'contact_id': str(contact.id),
                'account_id': str(account.id) if account else None,
                'deal_id': str(deal.id) if deal else None,
            },
            status=status.HTTP_201_CREATED,
        )
