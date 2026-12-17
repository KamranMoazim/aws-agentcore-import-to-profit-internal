# Mercury fixtures (day 26)

These responses were **written from Mercury's public API reference**, not captured from a live
account. No Mercury account (sandbox or production) was created for this build.

Sources: docs.mercury.com reference pages for `requestSendMoney`
(POST /account/{accountId}/request-send-money), `getSendMoneyApprovalRequest`
(GET /request-send-money/{requestId}), `listSendMoneyApprovalRequests`
(GET /request-send-money) and `getRecipient` (GET /recipient/{recipientId}), read 17 Dec 2026.

Field names, types and status values follow those pages. The IDs, amounts and names are the
running example's (synthetic). Things the docs do not show, and which these files assume:

- the exact JSON shape of 4xx error bodies (`{"errors": {"message": ...}}` is assumed);
- which response field echoes the request's `note` (the files put it in `memo`);
- what Mercury returns when the same `idempotencyKey` is sent twice (assumed: the first request).

Run `scripts/live_mercury.py` against the sandbox (`https://api-sandbox.mercury.com/api/v1`)
to replace these with recorded responses.
