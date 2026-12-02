"""Mixed pallets: a pallet's contents move to PalletItem lines, and a pallet links to its GRN.

Every existing pallet becomes a pallet with one line, so nothing is lost.
"""
import django.db.models.deletion
from django.db import migrations, models


def forwards(apps, schema_editor):
    Pallet = apps.get_model('inventory', 'Pallet')
    PalletItem = apps.get_model('inventory', 'PalletItem')
    for p in Pallet.objects.select_related('grn_item', 'container_item__grn_item').iterator():
        PalletItem.objects.create(
            pallet=p, product_id=p.product_id, quantity=p.quantity, expiry_date=p.expiry_date,
            grn_item_id=p.grn_item_id, container_item_id=p.container_item_id,
        )
        grn_item = p.grn_item or (p.container_item.grn_item if p.container_item else None)
        if grn_item:
            p.grn_id = grn_item.grn_id
            p.save(update_fields=['grn'])


def backwards(apps, schema_editor):
    Pallet = apps.get_model('inventory', 'Pallet')
    for p in Pallet.objects.iterator():
        first = p.items.order_by('pk').first()
        if first:
            p.product_id, p.quantity, p.expiry_date = first.product_id, first.quantity, first.expiry_date
            p.grn_item_id, p.container_item_id = first.grn_item_id, first.container_item_id
            p.save()


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0024_site_access'),
    ]

    operations = [
        migrations.CreateModel(
            name='PalletItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('quantity', models.PositiveIntegerField()),
                ('expiry_date', models.DateField(blank=True, null=True)),
                ('container_item', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                     related_name='pallet_items', to='inventory.containeritem')),
                ('grn_item', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                               related_name='pallet_items', to='inventory.grnitem')),
                ('pallet', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='items',
                                             to='inventory.pallet')),
                ('product', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='pallet_items',
                                              to='inventory.product')),
            ],
            options={'ordering': ['pk']},
        ),
        migrations.AddField(
            model_name='pallet',
            name='grn',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='pallets', to='inventory.goodsreceivednote'),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.RemoveField(model_name='pallet', name='container_item'),
        migrations.RemoveField(model_name='pallet', name='expiry_date'),
        migrations.RemoveField(model_name='pallet', name='grn_item'),
        migrations.RemoveField(model_name='pallet', name='product'),
        migrations.RemoveField(model_name='pallet', name='quantity'),
    ]
