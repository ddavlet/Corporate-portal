from django.db import migrations, models


class Migration(migrations.Migration):
    """Assistant write tools, package 2: new journal actions and the preview/execute phase.

    Additive only: `action` gets new choices (no schema change) and `phase` is a new column
    with a database default, so rows written by the previous image stay valid after a rollback.
    """

    dependencies = [
        ("mcp_server", "0003_delete_mcpservicecredential"),
    ]

    operations = [
        migrations.AddField(
            model_name="assistantactionlog",
            name="phase",
            field=models.CharField(
                blank=True,
                choices=[("preview", "preview"), ("execute", "execute")],
                db_default="",
                default="",
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="assistantactionlog",
            name="action",
            field=models.CharField(
                choices=[
                    ("resend_request_card", "resend_request_card"),
                    ("resend_invest_return_card", "resend_invest_return_card"),
                    ("resend_project_investment_card", "resend_project_investment_card"),
                    ("send_message", "send_message"),
                    ("add_comment", "add_comment"),
                    ("notify_me", "notify_me"),
                    ("reject_request", "reject_request"),
                    ("send_user_message", "send_user_message"),
                    ("link_expense", "link_expense"),
                    ("find_user", "find_user"),
                ],
                max_length=40,
            ),
        ),
    ]
