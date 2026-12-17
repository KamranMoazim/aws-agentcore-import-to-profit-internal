# TrueMargin articles

One X article per build day. Each has a cover in [covers](covers) (3000x1200, 5:2) and a short post to share it.

Nothing here has run on AWS yet; the "What you should see" tables come from the tests. Take the screenshots marked `[Image: ...]` after deploying.

Covers: `AWS_ICONS_DIR=package/icons python3 docs/articles/make_cover.py <day>` (text in `covers_text.py`).

## 1. [Incoterms Decide When the Inventory Is Yours - an Importer's Back Office on Aurora Serverless v2](01-incoterms-decide-when-the-inventory-is-yours.md)

![Cover 1](covers/cover-01.png)

Share post:

```
When does a container of tables become yours?
The PO says FOB, so: when it's loaded in China.
- 11 Incoterms as data
- title is the contract's call
- DB refuses POs that don't add up
- Aurora pauses at 0 ACU
Day 1 of 30 👇
```
