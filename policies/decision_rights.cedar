// Day 23: the decision rights, as AgentCore Policy on the triage Gateway.
//
// AgentCore generates the schema from the Gateway's tools: the caller is an AgentCore::OAuthUser
// (the person whose Cognito token the agent forwards), each tool is an action named
// "<target>___<tool>", each target is a group of its tools, and the only context is the tool's
// input. Nothing is allowed unless a permit matches and no forbid does, so a tool added to the
// Gateway later (a payment tool, say) is denied until someone writes a permit for it.
//
// {{gateway}} is replaced with the Gateway's ARN when the stack is built. A policy that names
// actions must name the Gateway.
//
// Limits that need a count or a sum (the supplier's last 90 days, the fleet's 1,000 USD a day)
// can't be written here: Cedar sees one call. The tool checks those (truemargin/triage/decision_rights.py).

// Reading is always allowed.
@id("read_tools")
permit (
    principal is AgentCore::OAuthUser,
    action in AgentCore::Action::"triage-read",
    resource == AgentCore::Gateway::"{{gateway}}"
);

// Proposing is always allowed: a person decides every proposal.
@id("propose")
permit (
    principal is AgentCore::OAuthUser,
    action == AgentCore::Action::"triage-propose___propose_resolution",
    resource == AgentCore::Gateway::"{{gateway}}"
);

// Quantity on receipt: under 2% of the line and under 200.00 USD.
@id("resolve_quantity_within_tolerance")
permit (
    principal is AgentCore::OAuthUser,
    action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
    resource == AgentCore::Gateway::"{{gateway}}"
)
when {
    ["match.quantity_short", "match.quantity_over"].contains(context.input.exception_type) &&
    context.input.variance_bp < 200 &&
    context.input.amount_usd_minor < 20000
};

// Unit price against the PO: under 1% and under 50.00 USD a line.
@id("resolve_price_within_tolerance")
permit (
    principal is AgentCore::OAuthUser,
    action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
    resource == AgentCore::Gateway::"{{gateway}}"
)
when {
    context.input.exception_type == "match.price" &&
    context.input.variance_bp < 100 &&
    context.input.amount_usd_minor < 5000
};

// Freight bill against the accrual: under 5% and under 300.00 USD.
@id("resolve_freight_within_tolerance")
permit (
    principal is AgentCore::OAuthUser,
    action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
    resource == AgentCore::Gateway::"{{gateway}}"
)
when {
    context.input.exception_type == "freight_vs_accrual" &&
    context.input.variance_bp < 500 &&
    context.input.amount_usd_minor < 30000
};

// Never alone: duty, a first SKU mapping, bank details, fraud. A forbid wins over any permit,
// including one somebody adds later by mistake.
@id("never_alone")
forbid (
    principal,
    action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
    resource == AgentCore::Gateway::"{{gateway}}"
)
when {
    ["duty_vs_estimate", "sku_match_needed", "vendor_bank_change", "rejected_as_fraud"]
        .contains(context.input.exception_type)
};

// A variance is a magnitude. A negative number would pass every "under" above.
@id("no_negative_variance")
forbid (
    principal,
    action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
    resource == AgentCore::Gateway::"{{gateway}}"
)
when { context.input.variance_bp < 0 || context.input.amount_usd_minor < 0 };

// Only the three triage targets. A payment or bank-detail tool put on this Gateway later stays
// denied even if someone writes a permit for it: a forbid can't be outvoted.
@id("only_triage_tools")
forbid (
    principal,
    action,
    resource == AgentCore::Gateway::"{{gateway}}"
)
unless {
    action in AgentCore::Action::"triage-read" ||
    action in AgentCore::Action::"triage-propose" ||
    action in AgentCore::Action::"triage-resolve"
};
