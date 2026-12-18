# Day 16: Put the ledger rules in the database

LinkedIn post for [16-port-the-ledger-rules-into-the-database.md](../16-port-the-ledger-rules-into-the-database.md).

```text
We paid a supplier a $4,152 deposit.
The system timed out after saving it. It retried.

Now the books show $8,304 of deposits.
The bank shows one wire.

Nobody notices until the balance is paid and the supplier appears to owe you $4,152 of tables.

The fix is in the database, not the app:
• An entry that doesn't balance can't be saved.
• The same event can't be booked twice.
• History can't be edited. Mistakes are reversed, not overwritten.

Why it matters: duplicate entries look like real money. They lead to wrong payments and wrong decisions.

Day 16 of 30 of TrueMargin: a double-entry ledger on Aurora PostgreSQL.

How does your team fix a wrong entry: edit it, or reverse it?

#Accounting #Bookkeeping #Finance #AWS
```
