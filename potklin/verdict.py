"""The final status of a mission, decided from evidence only.

Execution, checks, holdout, review and integrity are separate facts. `verified` needs all of them.
"""

EXECUTION = {"checks_passed": "completed", "model_finished_unverified": "completed", "verification_failed": "completed",
             "budget_exhausted": "budget_exhausted", "invalid_action": "stalled", "repeated_action": "stalled",
             "limit_exceeded": "limit_exceeded", "suspended": "suspended", "failed": "error"}
OUTCOMES = {"requirements_failed": "failed", "verified": "verified", "partially_verified": "partial", "checks_passed_non_discriminating": "unverified",
            "model_finished_unverified": "unverified", "budget_exhausted": "blocked", "invalid_action": "blocked",
            "repeated_action": "blocked", "limit_exceeded": "blocked", "suspended": "blocked"}
KEEPS_CHANGES = {"verified", "partially_verified", "requirements_failed", "checks_passed_non_discriminating", "model_finished_unverified"}


def passed(results):
    return all(r["passed"] for r in results)


def state_of(results):
    if not results:
        return "none"
    return "passed" if passed(results) else "failed"


def decide(stopped, has_checks, baseline, final, held, tampered, review, integrity, checkpoint_failed,
           holdout_requested=False):
    status = stopped
    if tampered:
        status = "protected_modified"
    elif has_checks and stopped != "failed":
        if held and not passed(held):
            status = "holdout_failed"
        elif final and passed(final):
            # Checks that already passed before the mission prove nothing about it.
            if passed(baseline):
                status = "checks_passed_non_discriminating"
            elif (stopped != "checks_passed" or review == "not_completed" or integrity
                  or (holdout_requested and not held)):
                # Only a finish the runtime accepted, with its checks passing at that moment, can be a success.
                status = "partially_verified"
            else:
                status = "verified"
        elif stopped == "model_finished_unverified":
            status = "verification_failed"
    if checkpoint_failed and status in KEEPS_CHANGES:
        status = "checkpoint_failed"
    return {"status": status, "outcome": OUTCOMES.get(status, "failed"), "verified": status == "verified",
            "verdict": {"execution": EXECUTION.get(stopped, "error"), "checks": state_of(final),
                        "holdout": state_of(held), "review": review, "integrity": integrity}}
