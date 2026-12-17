"""Landed cost per unit (day 10): each cost of a shipment spread over its lines by its own rule.

`allocate` spreads one cost over the lines it belongs to; `landed_cost` does it for every cost
of a shipment and sums the result per line and per SKU. Pure: no AWS, no database.
"""
