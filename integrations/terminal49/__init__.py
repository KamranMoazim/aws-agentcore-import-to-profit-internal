"""Terminal49: container tracking for ocean shipments (https://terminal49.com).

* ``client``: tracking requests, containers and transport events over the v2 JSON:API.
* ``webhooks``: signature check and parsing of webhook notifications.
* ``normalize``: turns both into ``truemargin.logistics.milestones.Event``.

The free developer plan tracks a handful of containers and has no webhooks, so the stack polls
on a schedule and the webhook route is there for a paid plan. Both feed the same code.
"""
