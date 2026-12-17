"""The right-hand panel of each article cover. Keep each bullet under ~40 characters."""

COVERS = {
    1: {
        "subtitle": "Incoterms decide when the inventory is yours.",
        "panels": [
            ("Domain", ["FOB: our goods once loaded on board",
                        "30% deposit, 70% against B/L copy",
                        "Title is the contract's call"]),
            ("AWS", ["Aurora Serverless v2, 0 ACU idle",
                     "Data API: no Lambda in the VPC",
                     "Migrations as a custom resource"]),
            ("Guardrails", ["DB rejects POs that don't add up",
                            "Integer minor units, no floats",
                            "IAM-signed API, ~$3/month idle"]),
        ],
    },
    2: {
        "subtitle": "A factory invoice is a contract. Read it like one.",
        "panels": [
            ("Domain", ["RMB is CNY; FOB Shenzhen isn't Yantian",
                        "Price, qty, Incoterm held to the PO",
                        "New bank details stop payment"]),
            ("AWS", ["SES inbound to S3, EventBridge",
                     "Step Functions polls BDA per file",
                     "Custom blueprint, page + box kept"]),
            ("Guardrails", ["Same PDF twice: one BDA job",
                            "Money read as text, never float",
                            "Account number cut to last 4"]),
        ],
    },
    3: {
        "subtitle": "The packing list is where the container's truth lives.",
        "panels": [
            ("Domain", ["19 cartons x 5 is 95, not 100",
                        "Gross, net, CBM, carton numbers",
                        "40HC: 76 CBM inside, ~68 loads"]),
            ("AWS", ["2nd BDA blueprint, same project",
                     "CrossCheck step after the Map",
                     "Shipment API: booking vs load"]),
            ("Guardrails", ["Grams and cm3, never floats",
                            "Totals recomputed from lines",
                            "Any order, same verdict"]),
        ],
    },
    4: {
        "subtitle": "Your supplier's SKU is not your SKU.",
        "panels": [
            ("Domain", ["Supplier code vs your SKU",
                        "Set of 2, carton of 6, a dozen",
                        "Wrong match: wrong cost and stock"]),
            ("AWS", ["Titan Text Embeddings V2",
                     "pgvector HNSW in Aurora",
                     "MatchItems step, item API"]),
            ("Guardrails", ["Never applied the first time",
                            "Confirmed by a person's IAM ARN",
                            "Size, colour, plug checked"]),
        ],
    },
    16: {
        "subtitle": "Port the ledger rules into the database.",
        "panels": [
            ("Domain", ["Debits equal credits, in USD",
                        "24-account importer chart",
                        "Mistakes fixed by reversal"]),
            ("AWS", ["Ledger schema on Aurora",
                     "Checks as deferred triggers",
                     "Ledger API on the HTTP API"]),
            ("Guardrails", ["Append-only: no UPDATE, DELETE",
                            "Key + SHA-256: retries book once",
                            "One reversal per entry"]),
        ],
    },
}
