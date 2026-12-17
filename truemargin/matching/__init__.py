"""Three-way match (day 12): PO x receipt x invoice, with the decision-rights tolerances.

`tolerance` holds the limits as data and judges one variance; `rates` converts a foreign
amount to USD for the dollar limits (a fixed stub until day 18); `engine` matches one PO line
and says what to pay, what is disputed, and which variances need a person.

Day 13 adds the claim: `liability` says whose loss a short is, `debit_note` and
`debit_note_pdf` make the note, `credit` is the supplier credit ledger, and `insurance`
holds the cargo insurance sums for losses that are ours.
"""
