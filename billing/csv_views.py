import os
import tempfile

from celery.result import AsyncResult
from django.core.cache import cache
from django.http import FileResponse
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from .tasks import generate_sales_invoice_csv, process_sales_invoice_csv


def _verify_task_owner(request, task_id):
    tenant = getattr(request.user, 'active_tenant', request.user)
    owner = cache.get(f"task_owner:{task_id}")
    return owner is not None and str(owner) == str(tenant.id)


def _csv_job_status(task_id):
    task = AsyncResult(task_id)
    payload = {
        'task_id': task_id,
        'state': task.state,
        'ready': task.ready(),
    }
    if task.state == 'SUCCESS':
        payload['result'] = task.result
    elif task.state == 'FAILURE':
        payload['error'] = str(task.result)
    return payload


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def export_sales_invoices_csv(request):
    tenant = getattr(request.user, 'active_tenant', request.user)
    filters = {key: request.query_params.get(key, '') for key in request.query_params.keys()}
    direct = request.query_params.get('direct', '').lower() in ['1', 'true', 'yes']

    if direct:
        try:
            result = generate_sales_invoice_csv(str(tenant.id), filters)
            file_path = result.get('file_path')
            filename = result.get('filename', f'sales-invoices-{tenant.id}.csv')
            if file_path and os.path.exists(file_path):
                return FileResponse(open(file_path, 'rb'), as_attachment=True, filename=filename)
        except Exception as e:
            return Response({'error': f'Direct CSV export failed: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    try:
        task = generate_sales_invoice_csv.delay(str(tenant.id), filters)
        cache.set(f"task_owner:{task.id}", str(tenant.id), timeout=86400)
        return Response({
            'success': True,
            'message': 'Sales CSV export queued in the background.',
            'task_id': task.id,
            'status_url': f'/api/billing/sales-invoices/csv-jobs/{task.id}/',
            'download_url': f'/api/billing/sales-invoices/csv-jobs/{task.id}/download/',
        }, status=status.HTTP_202_ACCEPTED)
    except Exception:
        # Fallback to direct synchronous export if Celery worker/broker is not responding
        try:
            result = generate_sales_invoice_csv(str(tenant.id), filters)
            file_path = result.get('file_path')
            filename = result.get('filename', f'sales-invoices-{tenant.id}.csv')
            if file_path and os.path.exists(file_path):
                return FileResponse(open(file_path, 'rb'), as_attachment=True, filename=filename)
        except Exception as e:
            return Response({'error': f'CSV export failed: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({'error': 'Failed to generate CSV export.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def sales_csv_job_status(request, task_id):
    if not _verify_task_owner(request, task_id):
        return Response({'error': 'Task not found.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(_csv_job_status(task_id))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def download_sales_csv(request, task_id):
    if not _verify_task_owner(request, task_id):
        return Response({'error': 'Task not found.'}, status=status.HTTP_404_NOT_FOUND)
    task = AsyncResult(task_id)
    if task.state == 'PENDING':
        return Response({'success': False, 'message': 'Export is still processing.'}, status=status.HTTP_202_ACCEPTED)
    if task.state == 'FAILURE':
        return Response({'success': False, 'message': 'Export failed.', 'error': str(task.result)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    result = task.result or {}
    file_path = result.get('file_path')
    filename = result.get('filename', f'sales-invoices-{task_id}.csv')
    if not file_path or not os.path.exists(file_path):
        return Response({'success': False, 'message': 'Export file is missing.'}, status=status.HTTP_404_NOT_FOUND)

    return FileResponse(open(file_path, 'rb'), as_attachment=True, filename=filename)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def upload_sales_invoices_csv(request):
    uploaded_file = request.FILES.get('file')
    if not uploaded_file:
        return Response({'error': 'CSV file is required using form key "file".'}, status=status.HTTP_400_BAD_REQUEST)

    if not uploaded_file.name.lower().endswith('.csv'):
        return Response({'error': 'Only CSV files are supported.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.csv')
        for chunk in uploaded_file.chunks():
            temp_file.write(chunk)
        temp_file.close()
    except Exception:
        return Response({'error': 'Unable to store CSV file for background processing.'}, status=status.HTTP_400_BAD_REQUEST)

    tenant = getattr(request.user, 'active_tenant', request.user)
    task = process_sales_invoice_csv.delay(temp_file.name, str(tenant.id))
    cache.set(f"task_owner:{task.id}", str(tenant.id), timeout=86400)
    return Response({
        'success': True,
        'message': 'Sales CSV import queued in the background.',
        'task_id': task.id,
        'status_url': f'/api/billing/sales-invoices/csv-jobs/{task.id}/',
    }, status=status.HTTP_202_ACCEPTED)