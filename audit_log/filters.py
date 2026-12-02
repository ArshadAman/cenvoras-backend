import django_filters
from .models import AuditLog

TECHNICAL_MODELS = {
    'StockPoint',
    'SalesInvoiceItem',
    'PurchaseBillItem',
    'CreditNoteItem',
    'DebitNoteItem',
    'StockTransferItem',
    'StockJournalItem',
    'GeneralLedgerEntry',
}

CATEGORY_MODELS = {
    'sales_purchase': [
        'SalesInvoice', 'SalesOrder', 'Quotation', 'DeliveryChallan',
        'PurchaseBill', 'PurchaseOrder', 'CreditNote', 'DebitNote',
        'Customer', 'Vendor',
    ],
    'inventory': [
        'Product', 'ProductBatch', 'Warehouse', 'StockTransfer',
        'StockJournal', 'BillOfMaterial', 'StockPoint',
    ],
    'accounting': [
        'Payment', 'GeneralLedgerEntry', 'LedgerAccount', 'BankAccount',
        'Expense', 'AdvancePayment',
    ],
    'hr': [
        'Employee', 'PayrollRun', 'Payslip', 'AttendanceRecord',
        'LeaveRequest', 'SalaryStructure', 'Department',
    ],
    'security': [
        'User', 'Role', 'TenantSettings', 'Backup',
    ],
}


class AuditLogFilter(django_filters.FilterSet):
    action = django_filters.CharFilter(method='filter_action')
    model_name = django_filters.CharFilter(method='filter_model_name')
    user_email = django_filters.CharFilter(field_name='user_email', lookup_expr='icontains')
    date_from = django_filters.DateFilter(field_name='timestamp__date', lookup_expr='gte')
    date_to = django_filters.DateFilter(field_name='timestamp__date', lookup_expr='lte')
    category = django_filters.CharFilter(method='filter_category')
    include_technical = django_filters.CharFilter(method='filter_include_technical')

    class Meta:
        model = AuditLog
        fields = ['action', 'model_name', 'user_email', 'date_from', 'date_to', 'category', 'include_technical']

    def filter_action(self, queryset, name, value):
        values = [v.strip().upper() for v in str(value).split(',') if v.strip()]
        if not values:
            return queryset
        return queryset.filter(action__in=values)

    def filter_model_name(self, queryset, name, value):
        values = [v.strip() for v in str(value).split(',') if v.strip()]
        if not values:
            return queryset
        return queryset.filter(model_name__in=values)

    def filter_category(self, queryset, name, value):
        models = CATEGORY_MODELS.get(str(value).strip())
        if not models:
            return queryset
        return queryset.filter(model_name__in=models)

    def filter_include_technical(self, queryset, name, value):
        # Actual exclusion when false is applied in view when parameter is omitted or false
        return queryset
