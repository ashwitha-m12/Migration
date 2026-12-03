"""
"How to fix it" for failed items: plain-English advice picked from the full error text.

Each rule is (words that must ALL appear in the error, advice). The first matching rule wins:
platform rules first, then the general ones. Add a rule whenever a colleague reports a new error.
"""
from __future__ import annotations

SNOWFLAKE = [
    (["change tracking"],
     "Its source table needs change tracking. In the new account run ALTER TABLE <source table> SET "
     "CHANGE_TRACKING = TRUE; for each table it reads, then press Restore again."),
    (["does not exist or not authorized"],
     "Something it depends on (a table, view, stage, warehouse or role) is missing in the new account, or your "
     "role can't see it. Look higher in this list for that object failing first and fix it; make sure the "
     "role is ACCOUNTADMIN; then press Restore again. Objects that already exist are kept."),
    (["insufficient privileges"],
     "Your role isn't allowed to do this. Use the role ACCOUNTADMIN on the Accounts page, then press Restore again."),
    (["already exists"],
     "An object with this name already exists in the new account. Restore into an empty account, or drop the "
     "existing object (or use Undo restore) and press Restore again."),
    (["invalid identifier"],
     "A column it uses doesn't exist. Usually the table it reads failed or was created differently - fix that "
     "table first (look higher in this list), then press Restore again."),
    (["warehouse"],
     "It needs a warehouse that doesn't exist or isn't running in the new account. Run SHOW WAREHOUSES; and "
     "check the warehouse in its definition exists (the warehouse step higher in this list), then press Restore again."),
    (["integration"],
     "It uses a storage or notification integration that isn't set up yet in the new account. Finish the "
     "integration first (see 'Things you still need to do'), then run the statement below."),
    (["notification"],
     "Auto-ingest needs a cloud event notification for the new account. Run SHOW PIPES; in the new account, "
     "copy the notification_channel value into your cloud bucket's event settings."),
    (["credentials"],
     "The stage needs a fresh key or token - Snowflake never reveals the old one. Recreate the stage with new "
     "credentials (or a storage integration), then run the statement below."),
    (["unsupported feature"],
     "This feature isn't available in the new account's edition, cloud or region. Choose a matching edition, "
     "or recreate the object without that feature."),
    (["not supported"],
     "This feature isn't available in the new account's edition, cloud or region. Choose a matching edition, "
     "or recreate the object without that feature."),
    (["syntax error"],
     "Snowflake couldn't read the statement. Copy the statement below into a worksheet in the new account and "
     "run it to see where; it is usually a feature the new account doesn't have."),
    (["certificate"],
     "The company network inspects encrypted traffic. Restart the app with Start.bat; if it still fails, use a "
     "phone hotspot or home Wi-Fi, or ask IT to exclude *.snowflakecomputing.com from SSL inspection."),
    (["timeout"],
     "Snowflake took too long. Use a bigger warehouse for the restore (or press Restore again - finished "
     "objects are kept)."),
]

AZURE = [
    (["authorizationfailed"],
     "The app login lacks permission. In the Azure portal give it the Contributor role on the resource group "
     "(see 'How do I get these details?'), wait 5 minutes and try again."),
    (["containernotfound"],
     "The container doesn't exist in the new storage account. Press Restore again - containers are created first."),
    (["authenticationfailed"],
     "The storage key or connection string is wrong or was rotated. Copy a fresh connection string from the "
     "storage account's Access keys page."),
]

NEO4J = [
    (["constraint"],
     "A constraint failed - usually duplicate values in a property that must be unique. Check the data in the "
     "old database, or remove the constraint and restore again."),
    (["memory"],
     "The new instance ran out of memory. Lower 'Rows per batch' under Advanced (for example 1000) and restore again."),
]

GENERAL = [
    (["timed out"], "The connection timed out. Check the network (a phone hotspot helps on office networks) and try again."),
    (["connection"], "The connection dropped. Check the network and press the button again - finished items are kept."),
]

RULES = {"snowflake": SNOWFLAKE, "azure": AZURE, "neo4j": NEO4J}
FALLBACK = ("Open 'Full error message' below for Snowflake's / the platform's exact words. If it shows a statement, "
            "run that statement yourself in the new account to see the reason, fix it, then press the button again.")


def fix_for(platform: str, text: str) -> str:
    low = (text or "").lower()
    for words, advice in RULES.get(platform, []) + GENERAL:
        if all(w in low for w in words):
            return advice
    return FALLBACK
