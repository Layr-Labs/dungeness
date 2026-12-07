------------------- MODULE GatewayRestartsKeepSpendLedger -------------------
EXTENDS Integers, FiniteSets, Sequences

CONSTANTS Cap, MaxRequests, MaxParallel, MaxRestarts,
          AdmissionChecksIncomplete, ReserveChecksIncomplete, ReloadsLedger

ASSUME MaxRestarts \in 0..1

\* See SKILL.md for source locations. Only accounting events are kept here.
\* Comments name ledger methods, not line numbers, so they outlive edits.
VARIABLES requests, released, events, restartAt, ledger, summary, admittedAfterIncomplete, startedAtCap

vars == <<requests, released, events, restartAt, ledger, summary, admittedAfterIncomplete, startedAtCap>>
Ids == 1..Len(requests)
Old == 1..restartAt
Current == Ids \ Old
Outstanding == Ids \ released
Results == {"active", "charged", "no_receipt", "no_budget"}
Settling == {r \in Current \cap Outstanding : requests[r] # "active"}

Journaled == {events[i].request : i \in 1..Len(events)}
EventDebits == Cardinality({i \in 1..Len(events) : events[i].budgetUsd = 1})
EventsIncomplete ==
    \E i \in 1..Len(events) : events[i].budgetUsd = -1 \/ ~events[i].receipt
CumulativeDebits == Cardinality({r \in Ids : requests[r] = "charged"})
\* A missing budget cost is on record at the usage write. A missing receipt is on
\* record once finish_model latches it or a replacement reads its journaled event.
\* A hold that a replacement recovers belongs to a call cut before its usage receipt
\* or before its release. A hold does not cap what the provider charged, so that cost
\* is unknown.
IncompleteIn(ids) ==
    \E r \in ids : \/ requests[r] = "no_budget"
                   \/ /\ requests[r] = "no_receipt"
                      /\ r \in released \cup (Old \cap Journaled)
                   \/ r \in Old \ released

\* requests is the run-wide model_requests count that MaxRequests limits.
EmptyLedger == [spent |-> 0, requests |-> 0, reservations |-> {}, incomplete |-> FALSE]
\* UsageLedger._write_summary_locked saves the request count and the exact holds
\* beside the spend, in one atomic replace.
Snapshot(l) ==
    [spent |-> l.spent, requests |-> l.requests,
     savedReservations |-> l.reservations,
     state |-> IF l.incomplete THEN "incomplete"
               ELSE IF l.reservations # {} THEN "pending" ELSE "settled"]

Larger(a, b) == IF a >= b THEN a ELSE b
\* UsageLedger._reload takes the larger of the summary and journal totals, keeps
\* the saved holds, and latches from either record or from any saved hold. The
\* summary here is always intact, so it is never behind the journal
\* (SummaryMatchesCumulativeEvents).
RecoveredLedger ==
    [spent |-> Larger(summary.spent, EventDebits),
     requests |-> Larger(summary.requests, Len(events)),
     reservations |-> summary.savedReservations,
     incomplete |-> \/ summary.state = "incomplete" \/ EventsIncomplete
                    \/ summary.savedReservations # {}]

Init ==
    /\ requests = <<>> /\ released = {} /\ events = <<>>
    /\ restartAt = -1
    /\ ledger = EmptyLedger /\ summary = Snapshot(EmptyLedger)
    /\ admittedAfterIncomplete = FALSE
    /\ startedAtCap = FALSE

TypeOK ==
    /\ \A r \in Ids : requests[r] \in Results
    /\ released \subseteq Ids
    /\ Len(events) <= Len(requests)
    /\ \A i \in 1..Len(events) :
           /\ events[i].request \in Ids
           /\ events[i].budgetUsd \in -1..1
           /\ events[i].receipt \in BOOLEAN
    /\ restartAt \in {-1} \cup (0..Len(requests))
    /\ Cardinality(Old) <= MaxRequests
    /\ Cardinality(Current) <= MaxRequests
    /\ ledger \in [spent : 0..Len(requests), requests : 0..Len(requests),
                   reservations : SUBSET Ids, incomplete : BOOLEAN]
    /\ summary \in [spent : 0..Len(requests), requests : 0..Len(requests),
                    savedReservations : SUBSET Ids,
                    state : {"incomplete", "pending", "settled"}]
    /\ admittedAfterIncomplete \in BOOLEAN
    /\ startedAtCap \in BOOLEAN

\* UsageLedger.admit_model holds the lock across availability, the request count
\* and the active request ID, and saves them in one summary write.
Admit ==
    /\ Settling = {}
    /\ ledger.requests < MaxRequests
    /\ (~(AdmissionChecksIncomplete \/ ReserveChecksIncomplete) \/ ~ledger.incomplete)
    /\ Cardinality(ledger.reservations) < MaxParallel
    /\ ledger.spent < Cap
    /\ requests' = Append(requests, "active")
    /\ ledger' = [ledger EXCEPT !.requests = @ + 1,
                                 !.reservations = @ \cup {Len(requests')}]
    /\ summary' = Snapshot(ledger')
    /\ admittedAfterIncomplete' = (admittedAfterIncomplete \/ IncompleteIn(Ids))
    /\ startedAtCap' = (startedAtCap \/ CumulativeDebits >= Cap)
    /\ UNCHANGED <<released, events, restartAt>>

\* The finalizer in Gateway.proxy_model writes the summary before appending
\* model.accounting and before finish_model releases the reservation. There is no
\* await between those writes, so only replacement can interrupt the sequence.
CanFinalize(r) == r \in Current \cap Outstanding

WriteUsage ==
    /\ Settling = {}
    /\ \E r \in Current, result \in Results \ {"active"} :
        /\ CanFinalize(r) /\ requests[r] = "active"
        /\ requests' = [requests EXCEPT ![r] = result]
        /\ ledger' = [ledger EXCEPT
                         !.spent = @ + IF result = "charged" THEN 1 ELSE 0,
                         !.incomplete = @ \/ result = "no_budget"]
        /\ summary' = Snapshot(ledger')
        /\ UNCHANGED <<released, events, restartAt, admittedAfterIncomplete, startedAtCap>>

AppendAccounting ==
    \E r \in Current :
        /\ CanFinalize(r) /\ requests[r] # "active" /\ r \notin Journaled
        \* -1 represents a null budget_usd, not a debit.
        /\ events' = Append(events,
             [request |-> r, receipt |-> requests[r] # "no_receipt",
              budgetUsd |-> CASE requests[r] = "charged" -> 1
                              [] requests[r] = "no_budget" -> -1
                              [] OTHER -> 0])
        /\ UNCHANGED <<requests, released, restartAt, ledger, summary, admittedAfterIncomplete, startedAtCap>>

ReleaseReservation ==
    \E r \in Current :
        /\ CanFinalize(r) /\ r \in Journaled
        /\ released' = released \cup {r}
        /\ ledger' = [ledger EXCEPT !.reservations = @ \ {r},
                                     !.incomplete = @ \/ requests[r] # "charged"]
        /\ summary' = Snapshot(ledger')
        /\ UNCHANGED <<requests, events, restartAt, admittedAfterIncomplete, startedAtCap>>

\* Gateway.__init__ constructs a UsageLedger on the same directory, and
\* UsageLedger.__init__ reloads before it rewrites the summary.
\* Old work cannot finalize in the replacement. Recovered holds stay reserved
\* and stop admission.
Restart ==
    /\ MaxRestarts = 1 /\ restartAt = -1
    /\ restartAt' = Len(requests)
    /\ ledger' = IF ReloadsLedger THEN RecoveredLedger ELSE EmptyLedger
    /\ summary' = Snapshot(ledger')
    /\ UNCHANGED <<requests, released, events, admittedAfterIncomplete, startedAtCap>>

\* An idle, blocked gateway can stay idle; a stranded current request cannot.
Idle ==
    /\ MaxRestarts = 0 \/ restartAt >= 0
    /\ Current \cap Outstanding = {}
    /\ \/ ledger.requests >= MaxRequests
       \/ (AdmissionChecksIncomplete \/ ReserveChecksIncomplete) /\ ledger.incomplete
       \/ Cardinality(ledger.reservations) >= MaxParallel
       \/ ledger.spent >= Cap
    /\ UNCHANGED vars

Next == Admit \/ WriteUsage \/ AppendAccounting \/ ReleaseReservation \/ Restart \/ Idle
Spec == Init /\ [][Next]_vars

NoCallStartsOnceSpendReachesCap == ~startedAtCap
OverrunStaysWithinHeadroom == CumulativeDebits < Cap + MaxParallel
IncompleteLatchSurvivesRestart == ~admittedAfterIncomplete
SummaryMatchesCumulativeEvents == summary.spent >= EventDebits
InFlightReservationsSurviveRestart == Outstanding = ledger.reservations
RecoveredAccountingMatchesRun ==
    /\ ledger.spent = CumulativeDebits
    /\ ledger.requests = Len(requests)
    /\ ledger.incomplete = IncompleteIn(Ids)

\* Check each negated witness separately. A violation proves reachability.
ReachNoConcurrentReservations == Cardinality(ledger.reservations) < MaxParallel
ReachNoBudgetCap == EventDebits < Cap
ReachNoOverrun == CumulativeDebits <= Cap
ReachNoMissingBudgetLatch == ~\E r \in Ids : requests[r] = "no_budget"
ReachNoMissingReceiptLatch == ~\E r \in released : requests[r] = "no_receipt"
ReachNoRestartWithJournaledDebit ==
    ~\E r \in Old \cap Journaled : requests[r] = "charged"
ReachNoRestartWithSummaryOnlyDebit ==
    ~\E r \in Old \ Journaled : requests[r] = "charged"
ReachNoRestartWithReservation == Old \cap Outstanding = {}
ReachNoRestartWithIncomplete == ~IncompleteIn(Old)
ReachNoRestartWithJournaledMissingReceipt ==
    ~\E r \in (Old \cap Journaled) \ released : requests[r] = "no_receipt"
\* For the request-limit configuration: after a replacement, the reloaded request
\* count is the only thing that blocks the next admission.
ReachNoRestartAtRequestLimit ==
    ~(/\ Old # {} /\ ledger.requests = MaxRequests /\ ~ledger.incomplete
      /\ Cardinality(ledger.reservations) < MaxParallel
      /\ ledger.spent < Cap)
=============================================================================
