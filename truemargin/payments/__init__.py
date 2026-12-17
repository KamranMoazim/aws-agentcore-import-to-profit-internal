"""Supplier payments: prepare, never pay (day 26).

A payment run is built from what is owed and due, every item is checked (evidence, bank
details, duplicates), a person approves the run in TrueMargin, and a second person releases
each payment in the bank. Nothing in this package moves money, and no agent calls it.
"""
