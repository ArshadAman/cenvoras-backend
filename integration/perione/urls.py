from django.urls import path
from . import views

urlpatterns = [
    path('config/', views.perione_config_view, name='perione-config'),
    path('config/test-connection/', views.test_connection_view, name='perione-test-connection'),
    path('document-status/', views.document_compliance_status_view, name='perione-document-status'),
    path('demo/clear/', views.clear_demo_records_view, name='perione-demo-clear'),
    path('eway-bills/', views.list_eway_bills, name='perione-ewb-list'),
    path('eway-bills/draft/', views.save_eway_bill_draft_view, name='perione-ewb-draft'),
    path('eway-bills/generate/', views.generate_eway_bill_view, name='perione-ewb-generate'),
    path('eway-bills/<uuid:pk>/part-b/', views.update_eway_bill_part_b_view, name='perione-ewb-part-b'),
    path('eway-bills/<uuid:pk>/extend/', views.extend_eway_bill_view, name='perione-ewb-extend'),
    path('eway-bills/<uuid:pk>/cancel/', views.cancel_eway_bill_view, name='perione-ewb-cancel'),
    path('eway-bills/<uuid:pk>/pdf/', views.eway_bill_pdf_view, name='perione-ewb-pdf'),
    path('invoices/<uuid:pk>/generate-edi/', views.generate_edi_view, name='perione-invoice-generate-edi'),
    path('einvoices/generate/', views.generate_einvoice_view, name='perione-einv-generate'),
    path('einvoices/<uuid:pk>/cancel/', views.cancel_einvoice_view, name='perione-einv-cancel'),
    path('lookup/gstin/', views.lookup_gstin_view, name='perione-lookup-gstin'),
    path('lookup/hsn/', views.lookup_hsn_view, name='perione-lookup-hsn'),
]
