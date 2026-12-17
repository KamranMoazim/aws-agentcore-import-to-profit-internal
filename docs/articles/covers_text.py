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
}
