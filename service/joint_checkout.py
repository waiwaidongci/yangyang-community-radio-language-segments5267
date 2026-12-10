"""Top-level alias for the joint-purchase checkout domain module."""
from .domain.joint_checkout import (
    CheckoutPlan,
    GroupPlan,
    LicenseSegment,
    allocate_payments,
    build_plan,
    configure,
    coverage_report,
    issue_program,
    list_bills,
    optimize_group,
    plan_checkout,
    read_bill,
    read_entitlement,
    settle_checkout,
    verify_coverage,
)

__all__ = [
    "CheckoutPlan", "GroupPlan", "LicenseSegment", "allocate_payments", "build_plan",
    "configure", "coverage_report", "issue_program", "list_bills", "optimize_group",
    "plan_checkout", "read_bill", "read_entitlement", "settle_checkout",
    "verify_coverage",
]
