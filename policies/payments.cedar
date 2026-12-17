// Day 26: who may touch the path to money.
//
// Self-contained and namespaced (TrueMargin::), so day 23's decision_rights.cedar can be
// loaded in the same policy set. The forbids come first and win over any permit, including
// any permit another file adds later: in Cedar, one matching forbid denies the request.

// No agent, ever, on any payment action: not to read a run, not to prepare one.
@id("payments-no-agent")
forbid (
    principal is TrueMargin::Agent,
    action in TrueMargin::Action::"PaymentActions",
    resource
);

// No agent, ever, near bank details: not to read them, not to enter, verify or reject a change.
@id("bank-details-no-agent")
forbid (
    principal is TrueMargin::Agent,
    action in TrueMargin::Action::"BankDetailActions",
    resource
);

// Releasing money happens in the bank, by a second person. TrueMargin has no such action.
@id("release-lives-in-the-bank")
forbid (
    principal,
    action == TrueMargin::Action::"ReleasePayment",
    resource
);

// Dual control: whoever prepared a run cannot approve it.
@id("preparer-cannot-approve")
forbid (
    principal is TrueMargin::Person,
    action == TrueMargin::Action::"ApprovePaymentRun",
    resource is TrueMargin::PaymentRun
)
when { resource.preparedBy == principal };

// Whoever entered new bank details cannot verify or reject them.
@id("enterer-cannot-verify")
forbid (
    principal is TrueMargin::Person,
    action in [TrueMargin::Action::"VerifyBankDetails", TrueMargin::Action::"RejectBankDetails"],
    resource is TrueMargin::PayeeAccount
)
when { resource.enteredBy == principal };

// AP clerks and the controller prepare, read and cancel runs.
@id("finance-prepares-runs")
permit (
    principal is TrueMargin::Person,
    action in [TrueMargin::Action::"PreparePaymentRun", TrueMargin::Action::"ReadPaymentRun",
               TrueMargin::Action::"CancelPaymentRun"],
    resource is TrueMargin::PaymentRun
)
when { principal.role == "ap_clerk" || principal.role == "controller" };

// An AP clerk approves a run in TrueMargin (the controller releases it in the bank).
@id("ap-clerk-approves")
permit (
    principal is TrueMargin::Person,
    action == TrueMargin::Action::"ApprovePaymentRun",
    resource is TrueMargin::PaymentRun
)
when { principal.role == "ap_clerk" };

// The controller confirms a factory wire was keyed in at the bank.
@id("controller-confirms-wires")
permit (
    principal is TrueMargin::Person,
    action == TrueMargin::Action::"MarkWireSent",
    resource is TrueMargin::PaymentRun
)
when { principal.role == "controller" };

// AP clerks and the controller read and enter bank details; only the controller decides a change.
@id("finance-enters-bank-details")
permit (
    principal is TrueMargin::Person,
    action in [TrueMargin::Action::"ReadBankDetails", TrueMargin::Action::"EnterBankDetails"],
    resource is TrueMargin::PayeeAccount
)
when { principal.role == "ap_clerk" || principal.role == "controller" };

@id("controller-decides-bank-changes")
permit (
    principal is TrueMargin::Person,
    action in [TrueMargin::Action::"VerifyBankDetails", TrueMargin::Action::"RejectBankDetails"],
    resource is TrueMargin::PayeeAccount
)
when { principal.role == "controller" };
