from django.db import migrations


class Migration(migrations.Migration):
    """Drop MCP service keys (table mcp_service_credential and its tenants M2M table).

    Both tables were emptied in prod before this migration. Service users and their
    tenant memberships are not touched.
    """

    dependencies = [
        ("mcp_server", "0002_assistantactionlog"),
    ]

    operations = [
        migrations.DeleteModel(
            name="McpServiceCredential",
        ),
    ]
