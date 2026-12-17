"""Shopify Admin GraphQL API: the open orders and stock levels for SKUs on a late container.

* ``client``: queries with cursor paging and cost-based throttling, one transport to swap.
* ``orders``: turns the GraphQL nodes into ``truemargin.logistics.order_impact.OrderLine``.
"""
