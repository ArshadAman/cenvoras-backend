from django.test import SimpleTestCase
from django.urls import resolve

from crm.tasks import parse_import_rows, process_bulk_lead_import


class BulkImportTests(SimpleTestCase):
    def test_parse_csv_with_bom_and_mapping(self):
        csv_bytes = '\ufeffFull Name,Mobile,Budget\nAman Sharma,9876543210,50L\n'.encode('utf-8')
        rows = parse_import_rows(
            csv_bytes,
            'leads.csv',
            column_mapping={'Full Name': 'name', 'Mobile': 'phone'},
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['name'], 'Aman Sharma')
        self.assertEqual(rows[0]['phone'], '9876543210')
        self.assertEqual(rows[0]['extra'], {'Budget': '50L'})

    def test_bulk_import_task_queue_and_route(self):
        self.assertEqual(process_bulk_lead_import.queue, 'crm_default')
        self.assertEqual(resolve('/api/crm/imports/').url_name, 'crm-imports-list')
