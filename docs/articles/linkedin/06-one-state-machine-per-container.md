# Day 6: One state machine per container

LinkedIn post for [06-one-state-machine-per-container.md](../06-one-state-machine-per-container.md).

```text
The port told us the container was unloaded at 11:25 on Dec 4.
Eleven minutes later it told us the ship arrived at 21:50 on Dec 3.

Both were true. They came in the wrong order, and one came twice.

If your system keeps one status column and writes whatever came last, the container just went backwards, and the clock on its free days at the terminal started on the wrong day.

The idea:
• A container is the smallest thing with its own dates.
• The dates are where the money is: free time, demurrage, detention.
• Every event goes into a log that is never rewritten.
• The status is what the log proves, whatever order it arrived in.

In the example, 2 days of demurrage and 2 of detention came to $550.

Day 6 of 30 of TrueMargin, with Step Functions.

Has a container of yours sat at the port past its last free day?

#Logistics #Shipping #SupplyChain #AWS
```
