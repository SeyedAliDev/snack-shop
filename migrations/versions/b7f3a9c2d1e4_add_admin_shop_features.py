"""Add storefront admin settings, discounts, uploads and shipping

Revision ID: b7f3a9c2d1e4
Revises: 6532e8f77c27
Create Date: 2026-12-23 06:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b7f3a9c2d1e4'
down_revision = '6532e8f77c27'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('product', schema=None) as batch_op:
        batch_op.add_column(sa.Column('description', sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column(
                'is_active',
                sa.Boolean(),
                nullable=False,
                server_default=sa.text('1'),
            )
        )
        batch_op.add_column(
            sa.Column(
                'low_stock_threshold',
                sa.Integer(),
                nullable=False,
                server_default='5',
            )
        )
        batch_op.add_column(
            sa.Column(
                'discount_percent',
                sa.Integer(),
                nullable=False,
                server_default='0',
            )
        )

    with op.batch_alter_table('orders', schema=None) as batch_op:
        batch_op.add_column(sa.Column('discount_total', sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                'shipping_status',
                sa.String(length=20),
                nullable=False,
                server_default='unfulfilled',
            )
        )
        batch_op.add_column(sa.Column('tracking_code', sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column('shipped_at', sa.DateTime(), nullable=True))

    with op.batch_alter_table('order_items', schema=None) as batch_op:
        batch_op.add_column(sa.Column('base_unit_price', sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                'discount_percent',
                sa.Integer(),
                nullable=False,
                server_default='0',
            )
        )
        batch_op.add_column(sa.Column('line_total', sa.Integer(), nullable=True))

    op.create_table(
        'store_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column(
            'shipping_fee',
            sa.Integer(),
            nullable=False,
            server_default='30000',
        ),
        sa.Column(
            'min_order_amount',
            sa.Integer(),
            nullable=False,
            server_default='0',
        ),
        sa.Column('support_phone', sa.String(length=30), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.execute(
        sa.text(
            "INSERT INTO store_settings (id, shipping_fee, min_order_amount, support_phone) "
            "VALUES (1, 30000, 0, '')"
        )
    )


def downgrade():
    op.drop_table('store_settings')

    with op.batch_alter_table('order_items', schema=None) as batch_op:
        batch_op.drop_column('line_total')
        batch_op.drop_column('discount_percent')
        batch_op.drop_column('base_unit_price')

    with op.batch_alter_table('orders', schema=None) as batch_op:
        batch_op.drop_column('shipped_at')
        batch_op.drop_column('tracking_code')
        batch_op.drop_column('shipping_status')
        batch_op.drop_column('discount_total')

    with op.batch_alter_table('product', schema=None) as batch_op:
        batch_op.drop_column('discount_percent')
        batch_op.drop_column('low_stock_threshold')
        batch_op.drop_column('is_active')
        batch_op.drop_column('description')
