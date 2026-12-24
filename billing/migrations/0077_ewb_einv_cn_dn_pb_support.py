from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0076_customer_pincode_einvoice_last_error_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='ewaybill',
            name='doc_type',
            field=models.CharField(
                choices=[
                    ('INV', 'Tax Invoice'),
                    ('CHL', 'Delivery Challan'),
                    ('BIL', 'Bill of Supply'),
                    ('CRN', 'Credit Note'),
                    ('DBN', 'Debit Note'),
                    ('OTH', 'Others'),
                ],
                default='INV',
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name='ewaybill',
            name='credit_note',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='eway_bills',
                to='billing.creditnote',
            ),
        ),
        migrations.AddField(
            model_name='ewaybill',
            name='debit_note',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='eway_bills',
                to='billing.debitnote',
            ),
        ),
        migrations.AddField(
            model_name='ewaybill',
            name='purchase_bill',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='eway_bills',
                to='billing.purchasebill',
            ),
        ),
        migrations.AddConstraint(
            model_name='ewaybill',
            constraint=models.UniqueConstraint(
                condition=models.Q(credit_note__isnull=False, status__in=['draft', 'submitting', 'generated']),
                fields=('credit_note',),
                name='uniq_active_ewb_per_credit_note',
            ),
        ),
        migrations.AddConstraint(
            model_name='ewaybill',
            constraint=models.UniqueConstraint(
                condition=models.Q(debit_note__isnull=False, status__in=['draft', 'submitting', 'generated']),
                fields=('debit_note',),
                name='uniq_active_ewb_per_debit_note',
            ),
        ),
        migrations.AddConstraint(
            model_name='ewaybill',
            constraint=models.UniqueConstraint(
                condition=models.Q(purchase_bill__isnull=False, status__in=['draft', 'submitting', 'generated']),
                fields=('purchase_bill',),
                name='uniq_active_ewb_per_purchase_bill',
            ),
        ),
        migrations.AlterField(
            model_name='einvoice',
            name='invoice',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='e_invoices',
                to='billing.salesinvoice',
            ),
        ),
        migrations.AddField(
            model_name='einvoice',
            name='credit_note',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='e_invoices',
                to='billing.creditnote',
            ),
        ),
        migrations.AddField(
            model_name='einvoice',
            name='debit_note',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='e_invoices',
                to='billing.debitnote',
            ),
        ),
        migrations.RemoveConstraint(
            model_name='einvoice',
            name='uniq_active_einvoice_per_invoice',
        ),
        migrations.AddConstraint(
            model_name='einvoice',
            constraint=models.UniqueConstraint(
                condition=models.Q(invoice__isnull=False, status__in=['pending', 'submitting', 'generated']),
                fields=('invoice',),
                name='uniq_active_einvoice_per_invoice',
            ),
        ),
        migrations.AddConstraint(
            model_name='einvoice',
            constraint=models.UniqueConstraint(
                condition=models.Q(credit_note__isnull=False, status__in=['pending', 'submitting', 'generated']),
                fields=('credit_note',),
                name='uniq_active_einvoice_per_credit_note',
            ),
        ),
        migrations.AddConstraint(
            model_name='einvoice',
            constraint=models.UniqueConstraint(
                condition=models.Q(debit_note__isnull=False, status__in=['pending', 'submitting', 'generated']),
                fields=('debit_note',),
                name='uniq_active_einvoice_per_debit_note',
            ),
        ),
    ]
