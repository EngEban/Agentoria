from alembic import op
import sqlalchemy as sa
revision='0002_tool_result_scope';down_revision='0001_initial'
def upgrade():
 op.add_column('tool_results',sa.Column('tool_key',sa.String,server_default=''))
 op.add_column('tool_results',sa.Column('payload_hash',sa.String,server_default=''))
 with op.batch_alter_table('tool_results') as batch:
  batch.create_unique_constraint('uq_tool_result_job_key',['job_id','tool_key'])
def downgrade():
 with op.batch_alter_table('tool_results') as batch:
  batch.drop_constraint('uq_tool_result_job_key',type_='unique')
 op.drop_column('tool_results','payload_hash');op.drop_column('tool_results','tool_key')
