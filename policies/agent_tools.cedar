// Day 29: what the supplier comms Gateway (day 25) and the reviewer Gateway (day 5) allow today,
// written as Cedar so they can share day 23's policy engine. A policy engine denies by default, so
// attaching one to a Gateway with no permits would stop that agent: these two permits keep every
// tool each Gateway already exposes, for the principal type its authorizer produces, and nothing
// else. The stop (policies/stop.cedar) is the forbid that overrides them.

// Day 25: the comms agent reads a letter's facts and stores a draft, as the signed-in person.
@id("supplier_comms_tools")
permit (
    principal is AgentCore::OAuthUser,
    action in AgentCore::Action::"supplier-comms",
    resource == AgentCore::Gateway::"{{gateway}}"
);

// Day 5: the reviewer reads documents and POs; its Gateway checks IAM, so the caller is the
// reviewer Runtime's role.
@id("reviewer_tools")
permit (
    principal is AgentCore::IamEntity,
    action in AgentCore::Action::"reviewer-tools",
    resource == AgentCore::Gateway::"{{gateway}}"
);
