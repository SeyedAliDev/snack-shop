"""Add payments and order owner

Revision ID: 6532e8f77c27
Revises: 865e2d4ddbf2
Create Date: 2026-12-23 04:18:42.055405

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '6532e8f77c27'
down_revision = '865e2d4ddbf2'
branch_labels = None
depends_on = None

ACTIVE_STATUSES_SQL = (
    "status IN ('created', 'pending', 'verifying', "
    "'verification_pending', 'request_unknown')"
)


def upgrade():
    op.create_table(
        'payments',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('order_id', sa.Integer(), nullable=False),
        sa.Column('amount_rial', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('environment', sa.String(length=16), nullable=False),
        sa.Column('merchant_id', sa.String(length=36), nullable=False),
        sa.Column('authority', sa.String(length=64), nullable=True),
        sa.Column('ref_id', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('verified_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['order_id'], ['orders.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('authority'),
    )
    op.create_index('ix_payments_order_id', 'payments', ['order_id'], unique=False)
    op.create_index(
        'uq_payments_active_order',
        'payments',
        ['order_id'],
        unique=True,
        sqlite_where=sa.text(ACTIVE_STATUSES_SQL),
    )

    with op.batch_alter_table('orders', schema=None) as batch_op:
        batch_op.add_column(sa.Column('user_id', sa.Integer(), nullable=True))
        batch_op.create_index(
            batch_op.f('ix_orders_user_id'), ['user_id'], unique=False
        )
        batch_op.create_foreign_key(
            'fk_orders_user_id_users', 'users', ['user_id'], ['id']
        )


def downgrade():
    with op.batch_alter_table('orders', schema=None) as batch_op:
        batch_op.drop_constraint('fk_orders_user_id_users', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_orders_user_id'))
        batch_op.drop_column('user_id')

    op.drop_index(
        'uq_payments_active_order',
        table_name='payments',
        sqlite_where=sa.text(ACTIVE_STATUSES_SQL),
    )
    op.drop_index('ix_payments_order_id', table_name='payments')
    op.drop_table('payments')
