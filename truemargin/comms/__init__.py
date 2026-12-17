"""Day 25: email to and from suppliers.

Out: the supplier comms agent drafts debit notes, delay inquiries and short-ship claims, in English
and, for a Chinese supplier, in Chinese too. A draft is text in the database. A person reads it,
may edit it, and presses send; only then does the approval backend hand it to SES. The agent has no
send tool and its role has no SES rights. The recipient comes from the supplier master, never from
the agent.

In: every inbound email is screened for a bank-detail change. One that asks for one becomes a
vendor_bank_change exception for the controller, who calls the supplier back on the number already
on file. Account numbers in the email are never stored, never parsed into payee details, and the
supplier's payments are held until the controller decides.
"""
