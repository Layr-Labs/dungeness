------------------- MODULE GatewayRestartsKeepSpendLedger -------------------
EXTENDS Integers, FiniteSets, Sequences

CONSTANTS Cap, MaxRequests, MaxParallel, MaxRestarts,
          AdmissionChecksIncomplete, ReserveChecksIncomplete, ReloadsLedger

ASSUME MaxRestarts \in 0..1

\* See SKILL.md for source locations. Only accounting events are kept here.
VARIABLES requests, released, events, restartAt, ledger, summary, admittedAfterIncomplete

vars == <<requests, released, events, restartAt, ledger, summary, admittedAfterIncomplete>>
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
IncompleteIn(ids) ==
    \E r \in ids : \/ requests[r] = "no_budget"
                   \/ /\ requests[r] = "no_receipt"
                      /\ r \in released \cup (Old \cap Journaled)

EmptyLedger == [spent |-> 0, reservations |-> {}, incomplete |-> FALSE]
\* gateway_usage.py:426-444 saves the exact holds beside the usage snapshot.
Snapshot(l) ==
    [spent |-> l.spent,
     savedReservations |-> IF ReloadsLedger THEN l.reservations ELSE {},
     state |-> IF l.incomplete THEN "incomplete"
               ELSE IF l.reservations # {} THEN "pending" ELSE "settled"]

\* gateway_usage.py:327-408 takes the larger of the summary and journal totals,
\* keeps the saved holds, and latches from either record.
RecoveredLedger ==
    [spent |-> IF summary.spent >= EventDebits THEN summary.spent ELSE EventDebits,
     reservations |-> summary.savedReservations,
     incomplete |-> summary.state = "incomplete" \/ EventsIncomplete]

Init ==
    /\ requests = <<>> /\ released = {} /\ events = <<>>
    /\ restartAt = -1
    /\ ledger = EmptyLedger /\ summary = Snapshot(EmptyLedger)
    /\ admittedAfterIncomplete = FALSE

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
    /\ ledger \in [spent : 0..Len(requests), reservations : SUBSET Ids, incomplete : BOOLEAN]
    /\ summary \in [spent : 0..Len(requests), savedReservations : SUBSET Ids,
                    state : {"incomplete", "pending", "settled"}]
    /\ admittedAfterIncomplete \in BOOLEAN

\* gateway_usage.py:633-683 holds the lock across availability, reserve and the
\* reservation write. Each modeled admission reserves one dollar unit.
Admit ==
    /\ Settling = {}
    /\ Cardinality(Current) < MaxRequests
    /\ (~(AdmissionChecksIncomplete \/ ReserveChecksIncomplete) \/ ~ledger.incomplete)
    /\ Cardinality(ledger.reservations) < MaxParallel
    /\ ledger.spent + Cardinality(ledger.reservations) < Cap
    /\ requests' = Append(requests, "active")
    /\ ledger' = [ledger EXCEPT !.reservations = @ \cup {Len(requests')}]
    /\ summary' = Snapshot(ledger')
    /\ admittedAfterIncomplete' = (admittedAfterIncomplete \/ IncompleteIn(Ids))
    /\ UNCHANGED <<released, events, restartAt>>

\* gateway_runtime.py:386,463,514 writes the summary before appending model.accounting
\* and before finish_model releases the reservation. There is no await between
\* those writes, so only replacement can interrupt the sequence.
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
        /\ UNCHANGED <<released, events, restartAt, admittedAfterIncomplete>>

AppendAccounting ==
    \E r \in Current :
        /\ CanFinalize(r) /\ requests[r] # "active" /\ r \notin Journaled
        \* -1 represents a null budget_usd, not a debit.
        /\ events' = Append(events,
             [request |-> r, receipt |-> requests[r] # "no_receipt",
              budgetUsd |-> CASE requests[r] = "charged" -> 1
                              [] requests[r] = "no_budget" -> -1
                              [] OTHER -> 0])
        /\ UNCHANGED <<requests, released, restartAt, ledger, summary, admittedAfterIncomplete>>

ReleaseReservation ==
    \E r \in Current :
        /\ CanFinalize(r) /\ r \in Journaled
        /\ released' = released \cup {r}
        /\ ledger' = [ledger EXCEPT !.reservations = @ \ {r},
                                     !.incomplete = @ \/ requests[r] # "charged"]
        /\ summary' = Snapshot(ledger')
        /\ UNCHANGED <<requests, events, restartAt, admittedAfterIncomplete>>

\* gateway_runtime.py:171-175 constructs a UsageLedger on the same directory.
\* gateway_usage.py:320-325 reloads before it rewrites the summary.
\* Old work cannot finalize in the replacement. Recovered holds stay reserved.
Restart ==
    /\ MaxRestarts = 1 /\ restartAt = -1
    /\ restartAt' = Len(requests)
    /\ ledger' = IF ReloadsLedger THEN RecoveredLedger ELSE EmptyLedger
    /\ summary' = Snapshot(ledger')
    /\ UNCHANGED <<requests, released, events, admittedAfterIncomplete>>

\* An idle, blocked gateway can stay idle; a stranded current request cannot.
Idle ==
    /\ MaxRestarts = 0 \/ restartAt >= 0
    /\ Current \cap Outstanding = {}
    /\ \/ Cardinality(Current) = MaxRequests
       \/ (AdmissionChecksIncomplete \/ ReserveChecksIncomplete) /\ ledger.incomplete
       \/ Cardinality(ledger.reservations) >= MaxParallel
       \/ ledger.spent + Cardinality(ledger.reservations) >= Cap
    /\ UNCHANGED vars

Next == Admit \/ WriteUsage \/ AppendAccounting \/ ReleaseReservation \/ Restart \/ Idle
Spec == Init /\ [][Next]_vars

BudgetRespectsPriorDebits == CumulativeDebits <= Cap
IncompleteLatchSurvivesRestart == ~admittedAfterIncomplete
SummaryMatchesCumulativeEvents == summary.spent >= EventDebits
InFlightReservationsSurviveRestart == Outstanding = ledger.reservations
RecoveredAccountingMatchesRun ==
    /\ ledger.spent = CumulativeDebits
    /\ ledger.incomplete = IncompleteIn(Ids)

\* Check each negated witness separately. A violation proves reachability.
ReachNoConcurrentReservations == Cardinality(ledger.reservations) < MaxParallel
ReachNoBudgetCap == EventDebits < Cap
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
=============================================================================
