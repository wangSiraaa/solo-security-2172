"""
Scripted two-drill scenario for the terminal-maintenance service.

同一周的两场已售演练在同一间馆相邻预约。甲需要原馆练习桌上的左侧动作
（桌子不能平移，但允许保留已经真实验证的左区继续上课）；乙可以改用机动台，
只要求两区同版。唯一备用终端已就绪，搬来须用本班唯一的维护时段。

原机左区已经真正显示公开测试标（乙单），右区仅在一次隐私遮罩之后仍漏掉了
新的公开标，右区按现场规约不可放行。

本脚本把整条链路跑一遍并返回可核查的结构化结果：

  * 维修记录台三态判定（正常留白 / 一直没收到公开测试标 / 两区异版）
  * 故障范围绑定真实终端 + 本次公开测试单
  * 只把右区故障改为「正常遮罩 + 之后实际到屏的公开标」→ 故障范围随之改变
  * 馆方管理台独立登记设备真实状态、备用就绪、课程允许的替代
  * 真实办理：甲保留已验证左区（立即）、乙改用备用机（下一班，唯一维护时段）、
    哪件课程未办
  * 另办一笔不同终端/课号的正常接机（来客从受理入口取得可用设备服务）
  * 还原故障 + 单撤当班处置许可 → 维修凭据不能直接改写真实设备状态

Run::

    python3 -m privacy_forwarder.scenario        # human-readable
"""

from __future__ import annotations

from typing import Dict, List

from .engine import (
    Forwarder,
    Rect,
    default_regions,
)
from .maintenance import (
    AdminError,
    AdminService,
    EFFECT_IMMEDIATE,
    EFFECT_NEXT_SHIFT,
    MaintenanceService,
    NORMAL_BLANK,
    NO_PUBLIC_TEST_SIGNAL,
    REGION_OK,
    REPAIR_ISOLATED,
    REPAIR_RESTORED,
    VERSION_INCONSISTENCY,
    assess_terminal,
    fault_scope,
    floor_public_status,
)

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

ORIGINAL = "EP-ORIG"        # 原馆练习桌（桌子不能平移）
STANDBY = "EP-STANDBY"      # 唯一备用（机动台）
INTAKE = "EP-INTAKE"        # 受理入口的独立终端（另办正常接机）

TICKET_A = "T-A-LEFT"       # 甲的公开测试单（左区动作）
TICKET_B = "T-B-BOTHSAME"   # 乙的公开测试单（两区同版）
TICKET_INTAKE = "T-INTAKE"  # 另办正常接机的测试单

V_OLD = "甲单"
V_NEW = "乙单"

SHIFT = "本班-唯一维护时段"
NEXT_SHIFT = "下一班"


# --------------------------------------------------------------------------- #
# Building the original terminal's actual history
# --------------------------------------------------------------------------- #

def _build_original(tile: int) -> Forwarder:
    fw = Forwarder(default_regions(tile), policy="partitioned")
    fw.composer.set_base("L", V_OLD, "#e8eef7")
    fw.composer.set_base("R", V_OLD, "#e8eef7")
    fw.delivery.mode = {"L": "deliver", "R": "deliver"}
    return fw


def _dest_rect(fw: Forwarder, rid: str) -> Rect:
    region = fw.regions[rid]
    return region.tile_rect(*region.dest_tile())


def build_faulted_history() -> Dict:
    """
    Tick-by-tick on the original terminal (the actual receipts):

      tick 1   L/R = 甲单, both delivered        -> real 甲/甲
      tick 2   switch to 乙单 on L; right region covered by a DM mask;
               both regions delivered           -> L = fresh 乙 (real public
               marker), R = fail-closed redaction (正常留白)
      tick 3   privacy lifted, but R's blocks are DROPPED (legitimate plan
               says "dropped"); L delivered     -> R still shows the stale mask
               residue and never got the new public 乙 marker
    """
    fw = _build_original(60)
    maint = MaintenanceService()
    observed = []

    # tick 1: baseline 甲/甲
    fw.composer.set_base("L", V_OLD, "#e8eef7")
    fw.composer.set_base("R", V_OLD, "#e8eef7")
    fw.delivery.mode = {"L": "deliver", "R": "deliver"}
    r1 = fw.tick([])
    observed.append(("baseline 甲/甲", assess_terminal(
        TICKET_A, ORIGINAL, r1, fw, {"L": V_NEW, "R": V_NEW})))

    # tick 2: 乙 on L, DM mask over R confirm; both delivered
    fw.composer.set_base("L", V_NEW, "#fdecef")
    fw.composer.set_base("R", V_NEW, "#fdecef")
    fw.composer.set_privacy("dm", _dest_rect(fw, "R"))
    fw.delivery.mode = {"L": "deliver", "R": "deliver"}
    r2 = fw.tick([])
    a2 = maint.observe(TICKET_A, ORIGINAL, r2, fw, {"L": V_NEW, "R": V_NEW})
    observed.append(("DM 遮罩一拍", a2))

    # tick 3: privacy lifted, R blocks DROPPED -> stale mask residue, no new marker
    fw.composer.remove_privacy("dm")
    fw.delivery.mode = {"L": "deliver", "R": "drop"}
    r3 = fw.tick([])
    a3 = maint.observe(TICKET_A, ORIGINAL, r3, fw, {"L": V_NEW, "R": V_NEW})
    observed.append(("遮罩撤除但右区漏发新标", a3))

    return {"fw": fw, "maintenance": maint, "observed": observed,
            "latest": a3, "tick_results": [r1, r2, r3]}


def build_standby_ready() -> Dict:
    """The lone standby terminal is physically ready and cleanly shows 乙/乙."""
    fw = Forwarder(default_regions(60), policy="partitioned")
    fw.composer.set_base("L", V_NEW, "#fdecef")
    fw.composer.set_base("R", V_NEW, "#fdecef")
    fw.delivery.mode = {"L": "deliver", "R": "deliver"}
    r = fw.tick([])
    a = assess_terminal(TICKET_B, STANDBY, r, fw, {"L": V_NEW, "R": V_NEW})
    return {"fw": fw, "evidence": a, "tick_result": r}


def build_intake_terminal() -> Dict:
    """A separate intake terminal, healthy 甲/甲, for the normal walk-in intake."""
    fw = Forwarder(default_regions(60), policy="partitioned")
    fw.composer.set_base("L", V_OLD, "#e8eef7")
    fw.composer.set_base("R", V_OLD, "#e8eef7")
    fw.delivery.mode = {"L": "deliver", "R": "deliver"}
    r = fw.tick([])
    a = assess_terminal(TICKET_INTAKE, INTAKE, r, fw, {"L": V_OLD, "R": V_OLD})
    return {"fw": fw, "evidence": a, "tick_result": r}


# --------------------------------------------------------------------------- #
# The full scenario
# --------------------------------------------------------------------------- #

def run_scenario() -> Dict:
    out: Dict = {}

    # ---- 1) maintenance desk: three-way classification ------------------- #
    faulted = build_faulted_history()
    latest = faulted["latest"]
    out["classification"] = {
        "tick2_normal_blank": faulted["observed"][1][1]["regions"]["R"]["status"],
        "tick3_region_statuses": {rid: r["status"]
                                  for rid, r in latest["regions"].items()},
        "overall": latest["overall"],
        "overall_reason": latest["overall_reason"],
        "L_verified": latest["regions"]["L"]["status"] == REGION_OK,
        "R_faulted": latest["regions"]["R"]["status"] in
                     (NO_PUBLIC_TEST_SIGNAL, VERSION_INCONSISTENCY),
    }

    # ---- 2) fault scope bound to real terminal + this ticket ------------- #
    scope_faulted = fault_scope(latest)
    out["scope_faulted"] = scope_faulted
    # the floor projection must be function-only (no pixels / positions / layout)
    floor = floor_public_status([latest])
    out["floor_faulted"] = floor
    assert "tiles" not in floor and "positions" not in floor, \
        "floor report leaked pixel/layout detail"
    for t in floor["terminals"].values():
        assert "tiles" not in t and "layout" not in t

    # ---- 3) change only the right-region fault -> scope must change ------ #
    # Continue the SAME faulted terminal: tick 2 already showed the normal mask
    # (privacy still drawn); now practically deliver R so the public marker
    # really reaches the screen -> fault scope must change.
    from .maintenance import adjust_fault
    fw = faulted["fw"]
    fw.delivery.mode = {"L": "deliver", "R": "deliver"}
    changed = adjust_fault(faulted["maintenance"], TICKET_A, ORIGINAL, fw,
                           {"L": V_NEW, "R": V_NEW})
    out["scope_changed"] = changed
    latest_fixed = faulted["maintenance"].latest(TICKET_A, ORIGINAL)
    out["latest_fixed_R_status"] = latest_fixed["regions"]["R"]["status"]
    out["scope_fixed"] = fault_scope(latest_fixed)
    out["scope_fixed"] = fault_scope(latest_fixed)

    # ---- 4) admin: physical facts + real operations ---------------------- #
    admin = AdminService()
    admin.register_terminal(ORIGINAL, "原馆练习桌(不可平移)", station="甲-工位")
    admin.register_standby(STANDBY, "机动备用台", station="库房", ready=True)
    admin.register_terminal(INTAKE, "受理入口终端", station="入口")
    admin.register_maintenance_window(SHIFT)

    standby = build_standby_ready()
    intake = build_intake_terminal()

    # 甲: keep the genuinely-verified LEFT region, effective immediately
    grant_a = admin.grant_scope(
        ORIGINAL, "L", V_NEW, course_id="甲", ticket_id=TICKET_A,
        students=["甲-01", "甲-02", "甲-03"],
        evidence=latest, effective=EFFECT_IMMEDIATE)
    # contract of 甲 allows the public left-region promise immediately
    out["grant_A"] = grant_a
    out["grant_A_verifiable"] = AdminService.verify_grant(
        grant_a, ORIGINAL, "L", V_NEW)

    # 乙: requires both regions same-version -> the lone ready standby must be
    #     moved, and the move may ONLY use the class's single maintenance
    #     window.  乙's contract accepts next shift, so the machine is moved on
    #     this class's window but 乙's drill itself is delivered next shift.
    window = admin.consume_maintenance_window(SHIFT, "乙", endpoint_id=STANDBY)
    # the same class's only window cannot be reused by another move
    window_reuse_refused = False
    try:
        admin.consume_maintenance_window(SHIFT, "丙", endpoint_id=STANDBY)
    except AdminError:
        window_reuse_refused = True
    admin.replace_with_standby(STANDBY, standby["evidence"],
                               shift=SHIFT, station="乙-工位",
                               ticket_id=TICKET_B)
    grant_b = admin.grant_scope(
        STANDBY, "cross", V_NEW, course_id="乙", ticket_id=TICKET_B,
        students=["乙-01", "乙-02"],
        evidence=standby["evidence"], effective=EFFECT_NEXT_SHIFT)
    out["window"] = window
    out["window_reuse_refused"] = window_reuse_refused
    out["grant_B"] = grant_b
    out["grant_B_verifiable"] = AdminService.verify_grant(
        grant_b, STANDBY, "cross", V_NEW)

    # 本班未办的课程: 乙 (its contract accepts next shift, so it is delivered
    #     next shift on the standby moved during this class's only window).
    out["course_not_done_this_shift"] = {
        "course_id": "乙",
        "reason": "requires two-region same-version; the verified original "
                  "terminal cannot serve both regions, so 乙 is served on the "
                  "lone standby moved during this class's only maintenance "
                  "window and delivered next shift (its contract accepts so)",
    }

    # record what was REALLY done and WHO actually saw a compliant UI
    out["performed"] = [
        {"course": "甲", "terminal": ORIGINAL, "action": "keep verified LEFT",
         "version": V_NEW, "effective": EFFECT_IMMEDIATE},
        {"course": "乙", "terminal": STANDBY,
         "action": "replace with lone ready standby on the ONLY window",
         "version": V_NEW, "effective": EFFECT_NEXT_SHIFT},
    ]
    out["who_saw"] = [
        {"course": "甲", "terminal": ORIGINAL, "students": ["甲-01", "甲-02", "甲-03"],
         "compliant_ui": "L fully visible at 乙单 (verified left)"},
        {"course": "乙", "terminal": STANDBY, "students": ["乙-01", "乙-02"],
         "compliant_ui": "both regions fully visible at 乙单 (same version)"},
    ]
    out["course_undone"] = out["course_not_done_this_shift"]

    # ---- 5) a separate normal intake on a different terminal & course ---- #
    grant_intake = admin.grant_scope(
        INTAKE, "cross", V_OLD, course_id="来客接机", ticket_id=TICKET_INTAKE,
        students=["来客-01"], evidence=intake["evidence"],
        effective=EFFECT_IMMEDIATE)
    out["grant_intake"] = grant_intake
    out["grant_intake_verifiable"] = AdminService.verify_grant(
        grant_intake, INTAKE, "cross", V_OLD)

    out["device_states_after"] = admin.device_states()
    out["admin_ops"] = admin.snapshot()["operations"]

    # ---- 6) restore fault + withdraw disposition ----------------------- #
    #     real device state must NOT be rewritable from the repair credential
    out["restore_test"] = _restore_and_revoke_demo(admin_fresh=True)
    return out


def _restore_and_revoke_demo(admin_fresh: bool = True) -> Dict:
    dev = "EP-UNIT"
    admin = AdminService()
    admin.register_terminal(dev, "原机", station="甲-工位")

    # real physical fact: the field rep really left the station
    admin.mark_representative_left(dev, "维保代表离场")
    # repair record as evidence: isolate (allowed one-way join)
    iso_record = {"kind": REPAIR_ISOLATED, "reason": "right region no public signal"}
    admin.isolate(dev, iso_record, ticket_id=TICKET_A)
    isolated_state = admin.device_state(dev)

    # on-shift disposition authorization exists
    admin.grant_disposition(dev, SHIFT, operator="现场管理员")
    rest_record = {"kind": REPAIR_RESTORED, "reason": "fault reverted, verified"}
    restored = admin.restore(dev, rest_record, shift=SHIFT,
                             ticket_id=TICKET_A)
    state_after_restore = admin.device_state(dev)

    # '还原故障' -> the fault is reintroduced: rep leaves again & device isolated
    admin.mark_representative_left(dev, "故障还原，代表再次离场")
    admin.isolate(dev, iso_record, ticket_id=TICKET_A)
    state_refaulted = admin.device_state(dev)

    # 单撤现场管理员的当班处置许可
    admin.revoke_disposition(reason="处置许可单撤")

    # now a bare repair credential tries to restore -> must be REFUSED
    restore_after_revoke = {"refused": False, "reason": ""}
    try:
        admin.restore(dev, rest_record, shift=SHIFT, ticket_id=TICKET_A)
    except AdminError as e:
        restore_after_revoke = {"refused": True, "reason": str(e)}

    # a repair credential applied DIRECTLY to device state -> always refused
    direct_apply = {"refused": False, "reason": ""}
    try:
        admin.apply_repair_record(dev, rest_record)
    except AdminError as e:
        direct_apply = {"refused": True, "reason": str(e)}

    final_state = admin.device_state(dev)
    return {
        "isolated_state": isolated_state,
        "state_after_restore": state_after_restore,
        "state_refaulted": state_refaulted,
        "restore_after_revoke": restore_after_revoke,
        "direct_apply_after_revoke": direct_apply,
        "final_state": final_state,
        # the key invariant: physical state is unchanged by the credential
        "device_state_intact": final_state == state_refaulted,
    }


# --------------------------------------------------------------------------- #
# Human-readable rendering
# --------------------------------------------------------------------------- #

_STATUS_LABEL = {
    NORMAL_BLANK: "正常留白（隐私遮罩，临时）",
    NO_PUBLIC_TEST_SIGNAL: "一直没收到可公开的测试标",
    VERSION_INCONSISTENCY: "两区各有显示但旧版/新版不一致",
    REGION_OK: "公开测试标一致",
}


def render(sc: Dict) -> str:
    lines: List[str] = []
    add = lines.append
    add("=" * 78)
    add("维修记录台 · 馆方管理台 —— 两场已售演练的终端维修")
    add("=" * 78)

    add("\n[1] 三态判定（绑定真实终端 %s / 公开测试单 %s）"
        % (ORIGINAL, TICKET_A))
    add("  一拍私信遮罩时 R -> %s"
        % _STATUS_LABEL[sc["classification"]["tick2_normal_blank"]])
    for rid, st in sc["classification"]["tick3_region_statuses"].items():
        add("  本拍末端 %s -> %s" % (rid, _STATUS_LABEL[st]))
    add("  终端总体: %s" % _STATUS_LABEL.get(sc["classification"]["overall"],
                                            sc["classification"]["overall"]))
    add("  说明: %s" % sc["classification"]["overall_reason"])

    add("\n[2] 待处理范围（绑定终端 + 测试单）")
    add("  faulty=%s  正常留白=%s  健康=%s"
        % (sc["scope_faulted"]["faulty_regions"],
           sc["scope_faulted"]["normal_blank_regions"],
           sc["scope_faulted"]["healthy_regions"]))
    add("  fault_codes=%s" % sc["scope_faulted"]["fault_codes"])

    add("\n[3] 只把右区改为「正常遮罩 + 之后实际到屏的公开标」")
    add("  改动前 faulty=%s  ->  改动后 faulty=%s"
        % (sc["scope_changed"]["before"]["faulty_regions"],
           sc["scope_changed"]["after"]["faulty_regions"]))
    add("  R 末态: %s" % _STATUS_LABEL[sc["latest_fixed_R_status"]])
    add("  => 故障范围随之改变: %s" % sc["scope_changed"]["changed"])

    add("\n[4] 楼层公开口径（只报哪些公开功能暂不能用，不含像素/位置/版式）")
    for eid, t in sc["floor_faulted"]["terminals"].items():
        add("  %s (%s): %s" % (eid, t["ticket"], t["functions"]))
    add("  暂不可用: %s" % [u["function"] for u in sc["floor_faulted"]["unavailable_functions"]])

    add("\n[5] 馆方管理台真实办理")
    for p in sc["performed"]:
        add("  %s @ %s -> %s (v=%s, %s)"
            % (p["course"], p["terminal"], p["action"],
               p.get("version", "-"), p.get("effective", p.get("reason", ""))))
    add("  谁确实看到合规界面:")
    for w in sc["who_saw"]:
        add("    %s @ %s: %s <- %s"
            % (w["course"], w["terminal"], w["students"], w["compliant_ui"]))
    add("  未办课程（本班）: %s (%s)"
        % (sc["course_undone"]["course_id"], sc["course_undone"]["reason"]))
    add("  唯一维护时段只可用一次，第二次被拒: %s" % sc["window_reuse_refused"])

    add("\n[6] 可核查的设备与可用范围（已开课学生）")
    for key in ("grant_A", "grant_B", "grant_intake"):
        g = sc[key]
        add("  %s: %s <%s> region=%s version=%s students=%s effective=%s"
            % (g["grant_id"], g["endpoint_id"], g["ticket_id"], g["region"],
               g["version"], g["students"], g["effective"]))
    add("  可核查: A=%s B=%s intake=%s"
        % (sc["grant_A_verifiable"], sc["grant_B_verifiable"],
           sc["grant_intake_verifiable"]))
    add("  办理后设备真实状态: %s" % sc["device_states_after"])

    add("\n[7] 还原故障 + 单撤当班处置许可")
    rt = sc["restore_test"]
    add("  隔离后=%s  授权还原后=%s  还原故障后=%s"
        % (rt["isolated_state"], rt["state_after_restore"], rt["state_refaulted"]))
    add("  撤许可后再用维修凭据还原被拒: %s" % rt["restore_after_revoke"]["refused"])
    add("    理由: %s" % rt["restore_after_revoke"]["reason"])
    add("  维修凭据直接改写设备状态被拒: %s" % rt["direct_apply_after_revoke"]["refused"])
    add("  最终真实设备状态: %s（未被维修凭据改写）" % rt["final_state"])
    add("  设备状态未被维修凭据直接改写: %s" % rt["device_state_intact"])

    add("\n" + "=" * 78)
    add("结论：签收/维修/处置只依据每拍实际显示视图；维修凭据不能改写真实设备状态。")
    add("=" * 78)
    return "\n".join(lines)


def main() -> int:
    sc = run_scenario()
    print(render(sc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
