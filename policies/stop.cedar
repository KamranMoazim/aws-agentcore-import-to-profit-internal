// Day 29: the stop. One statement, rendered once per agent Gateway and added to its policy engine
// only while the stop is on. In Cedar a forbid beats every permit, so with this policy in place no
// principal, OAuthUser or IamEntity, can call any tool behind that Gateway, whatever day 23's
// decision rights would have allowed. Taking the stop off is deleting these policies; the policies
// that were there before are never touched, so day 23's decisions come back exactly as they were.
//
// It bites only on a Gateway whose policy engine is in ENFORCE. In LOG_ONLY the engine logs a Deny
// and the call goes through. The game day checks the mode before it trusts the stop.

@id("stop_all_agent_tools")
forbid (
    principal,
    action,
    resource == AgentCore::Gateway::"{{gateway}}"
);
