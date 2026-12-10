"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, index, joint_checkout, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    joint_checkout.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


# 联购结账的主动作名采用题目语义的 kebab-case；同时注册一组同义动作名，
# 方便不同入口（CLI / HTTP / 直接 dispatch）按同一契约调用。
_PLAN = joint_checkout.plan_checkout
_SETTLE = joint_checkout.settle_checkout
_READ = joint_checkout.read_bill
_LIST = joint_checkout.list_bills
_VERIFY = joint_checkout.verify_coverage
_ISSUE = joint_checkout.issue_program
_ENTITLEMENT = joint_checkout.read_entitlement

JOINT_CHECKOUT_ACTIONS = {
    # 只算分摊与覆盖，不落账。
    "plan-joint-checkout": _PLAN,
    "quote-joint-checkout": _PLAN,
    "plan-joint-purchase": _PLAN,
    "quote-joint-purchase": _PLAN,
    "plan-co-purchase-checkout": _PLAN,
    "plan-group-purchase": _PLAN,
    "quote-group-purchase": _PLAN,
    "plan-bundle-checkout": _PLAN,
    "quote-bundle": _PLAN,
    "plan-license-bundle": _PLAN,
    "compute-joint-allocation": _PLAN,
    "allocate-joint-payment": _PLAN,
    # 联购结账主流程：分摊 + 开单 + 按单扣款 + 固化账单。
    "joint-checkout": _SETTLE,
    "joint-purchase-checkout": _SETTLE,
    "co-purchase-checkout": _SETTLE,
    "group-purchase-checkout": _SETTLE,
    "bundle-checkout": _SETTLE,
    "license-bundle-checkout": _SETTLE,
    "create-joint-checkout": _SETTLE,
    "open-joint-checkout": _SETTLE,
    "start-joint-checkout": _SETTLE,
    "register-joint-checkout": _SETTLE,
    "settle-joint-checkout": _SETTLE,
    "settle-joint-purchase": _SETTLE,
    "pay-joint-checkout": _SETTLE,
    "pay-joint-purchase": _SETTLE,
    "commit-joint-checkout": _SETTLE,
    "confirm-joint-checkout": _SETTLE,
    "checkout-joint-purchase": _SETTLE,
    "checkout-group-purchase": _SETTLE,
    "joint-checkout-settle": _SETTLE,
    "joint-purchase-settle": _SETTLE,
    "create-checkout-bill": _SETTLE,
    "create-joint-bill": _SETTLE,
    "open-joint-bill": _SETTLE,
    # 账单回读（读路径始终重读已提交状态，不声明重放）。
    "read-joint-bill": _READ,
    "read-checkout-bill": _READ,
    "read-joint-checkout": _READ,
    "read-joint-purchase-bill": _READ,
    "read-joint-purchase": _READ,
    "read-group-purchase-bill": _READ,
    "get-joint-bill": _READ,
    "get-checkout-bill": _READ,
    "get-checkout": _READ,
    "read-checkout": _READ,
    "read-bill": _READ,
    "bill-readback": _READ,
    "read-bill-back": _READ,
    "show-joint-bill": _READ,
    "show-checkout-bill": _READ,
    "query-joint-bill": _READ,
    "list-joint-bills": _LIST,
    "list-checkout-bills": _LIST,
    "list-joint-purchases": _LIST,
    # 两张许可的秒级覆盖核验。
    "verify-broadcast-coverage": _VERIFY,
    "check-broadcast-authorization": _VERIFY,
    "verify-broadcast-license": _VERIFY,
    "check-broadcast-license": _VERIFY,
    "verify-broadcast-license-coverage": _VERIFY,
    "verify-joint-license-coverage": _VERIFY,
    "check-license-continuity": _VERIFY,
    "verify-license-continuity": _VERIFY,
    "check-broadcast-window": _VERIFY,
    # 已付台领取全场节目；缺一秒授权即停发。
    "issue-broadcast-program": _ISSUE,
    "claim-broadcast-program": _ISSUE,
    "deliver-broadcast-program": _ISSUE,
    "release-broadcast-program": _ISSUE,
    "receive-full-broadcast": _ISSUE,
    "grant-broadcast-access": _ISSUE,
    "read-broadcast-entitlement": _ENTITLEMENT,
    "check-broadcast-entitlement": _ENTITLEMENT,
    "show-broadcast-entitlement": _ENTITLEMENT,
}

ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "edition-change-summary": releases.edition_changes,
    "stage-radio-segment-edition": stage,
    "publish-radio-segment-edition": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "find-aligned-radio-excerpts": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "diagnose-radio-anchor-timing": index.reconcile,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-radio-alignment-question": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "record-evidence-diagnostic": desk.record_diagnostic,
    "diagnostic-run-history": desk.diagnostic_timeline,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    **JOINT_CHECKOUT_ACTIONS,
}

# 只有写账单/扣款的动作声明可凭 Idempotency-Key 重放：同键并发重试由
# Application 的回执表保证操作只执行一次；领域层再按业务单号去重。
REPLAY_ACTIONS = {
    name for name, handler in JOINT_CHECKOUT_ACTIONS.items()
    if handler is joint_checkout.settle_checkout
}
