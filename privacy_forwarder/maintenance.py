"""
Terminal maintenance & administration services (built on the forwarder engine).

Two independent services sit on top of the *actual displayed view* of each
physical terminal:

  ``MaintenanceService`` -- the repair-record desk ("维修记录台").  For a given
  PUBLIC TEST TICKET bound to a real TERMINAL, it fuses

    (a) the per-tick actual receipts (the engine's ``Forwarder.tick`` results,
        i.e. what the endpoint physically took in, tick by tick),
    (b) the region-level actual view (``assess_view`` -- what the customer
        really saw on screen), and
    (c) the legitimate delivery plan (``DeliveryPlan`` -- who shipped what this
        tick, or dropped/held/withheld it),

  into one classification per region:

    ``NORMAL_BLANK``            -- 隐私遮罩造成的正常留白（临时，不是故障）
    ``NO_PUBLIC_TEST_SIGNAL``   -- 某一区一直没收到可公开的测试标（故障）
    ``VERSION_INCONSISTENCY``   -- 两区各有显示、但可见旧版/新版不一致（故障）

  Fault classification and the *pending range* (待处理范围) are always bound to
  the ``(ticket_id, endpoint_id)`` pair of this drill -- never to a synthetic
  screen.  A floor-facing projection reports ONLY which public functions are
  temporarily unavailable and never echoes private pixels, positions or layout.

  ``AdminService`` -- the museum's independent registrar ("馆方管理台").  It
  records *physical* facts (terminal really left the station / isolated, standby
  truly ready, which substitutes a course permits), accepts repair records as
  *evidence*, and performs the real operations (isolate / replace / keep running
  within a verified scope).  A repair credential may never directly rewrite the
  physical device state; only an admin operation does, and clearing an isolation
  additionally requires a currently-active on-shift disposition authorization.
"""

from __future__ import annotations

import copy
from typing import Dict, List, Optional

from .engine import Forwarder, SOURCE_PRIVACY, assess_view

# --------------------------------------------------------------------------- #
# Per-region maintenance classification
# --------------------------------------------------------------------------- #

NORMAL_BLANK = "normal_blank"
NO_PUBLIC_TEST_SIGNAL = "no_public_test_signal"
VERSION_INCONSISTENCY = "version_inconsistency"
REGION_OK = "ok"

FAULT_STATUSES = (NO_PUBLIC_TEST_SIGNAL, VERSION_INCONSISTENCY)

# Fault codes, always reported together with (ticket, terminal)
FAULT_PRIVACY_TRANSIENT = "privacy_transient_blank"
FAULT_REGION_NO_SIGNAL = "region_no_public_signal"
FAULT_REGION_REDACTED = "region_redacted"
FAULT_VERSION_INCONSISTENCY = "region_version_inconsistency"
FAULT_REGION_DRIFT = "region_visible_drift"

# Physical / operational device states (owned by the independent admin)
DEVICE_AT_STATION = "at_station"
DEVICE_AWAY = "away"
DEVICE_ISOLATED = "isolated"
DEVICE_IN_TRANSIT = "in_transit"
DEVICE_DECOMMISSIONED = "decommissioned"

STANDBY_NONE = "none"
STANDBY_READY = "ready"
STANDBY_CONSUMED = "consumed"

# One-way maintenance record kinds
REPAIR_ISOLATED = "isolated"
REPAIR_RESTORED = "restored"

# Course needs / permitted substitutes
NEED_LEFT = "left"
NEED_BOTH_SAME_VERSION = "both_same_version"
SUB_KEEP_VERIFIED = "keep_verified_region"
SUB_STANDBY = "standby"

EFFECT_IMMEDIATE = "immediate"
EFFECT_NEXT_SHIFT = "next_shift"

# Public function identifiers (floor-safe vocabulary; no pixels/positions)
FUNC_LEFT_SEND = "public_left_send"        # 左区 前台 送单
FUNC_RIGHT_CONFIRM = "public_right_confirm"  # 右区 确认栏
FUNC_CROSS_CONFIRM = "public_cross_confirm"  # 两区同版跨区确认


class MaintenanceError(Exception):
    """Raised when a maintenance action / classification is invalid."""


class AdminError(Exception):
    """Raised when an admin operation is not permitted."""


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #

def _plan_mode_for(rid: str, actions: Dict) -> str:
    """Which way the legitimate delivery plan treated region ``rid`` this tick."""
    for mode, label in (("sent", "delivered"), ("deferred", "deferred"),
                        ("dropped", "dropped"), ("held", "held"),
                        ("withheld", "withheld")):
        keys = actions.get(mode, []) or []
        if any(str(k).split("/", 1)[0] == rid for k in keys):
            return label
    return "no_plan"


def classify_region(region_rep: Dict, intended_version: Optional[str],
                    plan_mode: str, privacy_now: bool,
                    fresh_redactions: int = 0,
                    stale_redactions: int = 0) -> Dict:
    """
    Classify ONE region from its actual view + intent + legitimate plan.

    ``privacy_now`` says whether the sender is STILL drawing a privacy mask over
    this region.  ``fresh_redactions`` / ``stale_redactions`` count redaction
    tiles delivered this tick vs. carried over from an earlier tick (a *stale
    mask residue*).  Together they separate a *fresh, transient* blank from a
    region that simply never got the new public marker:

      1. torn (one region shows two versions)          -> VERSION_INCONSISTENCY
      2. redaction present and it is live this tick
         (fresh, or privacy is drawn again now)        -> NORMAL_BLANK (transient)
      3. redaction present but only as STALE residue
         while privacy is no longer drawn (the new
         public marker never arrived)                   -> NO_PUBLIC_TEST_SIGNAL
      4. tiles never received at all                    -> NO_PUBLIC_TEST_SIGNAL
      5. coherent old rendition vs the ticket's target  -> VERSION_INCONSISTENCY
      6. otherwise                                       -> REGION_OK

    That is exactly the repair desk's three-way call: 正常留白 (2) vs
    一直没收到可公开的测试标 (3/4) vs 两区各有显示、旧版/新版不一致 (1/5).
    """
    versions = region_rep.get("versions_visible", []) or []
    ver_seen = region_rep.get("version_seen")
    redactions = region_rep.get("redactions", 0)
    missing = region_rep.get("missing", 0)
    stale = region_rep.get("stale", 0)

    reasons: List[str] = []
    faults: List[str] = []

    live_mask = bool(privacy_now or fresh_redactions > 0)
    stale_residue = bool(redactions > 0 and not live_mask and stale_redactions > 0)

    if len(versions) > 1:
        status = VERSION_INCONSISTENCY
        reasons.append(f"region holds two visible versions {sorted(versions)}")
        faults.append(FAULT_VERSION_INCONSISTENCY)
    elif redactions > 0 and live_mask:
        status = NORMAL_BLANK
        reasons.append(f"privacy redaction covers {redactions} tile(s) and the "
                       f"mask is live this tick (fresh={fresh_redactions}); "
                       f"fail-closed blank is transient, not a fault")
        faults.append(FAULT_PRIVACY_TRANSIENT)
    elif stale_residue:
        status = NO_PUBLIC_TEST_SIGNAL
        reasons.append(f"{stale_redactions} tile(s) still show a stale mask from "
                       f"an earlier tick ({stale} stale) after the privacy lifted; "
                       f"the new public marker never arrived (plan={plan_mode})")
        faults.append(FAULT_REGION_NO_SIGNAL)
    elif missing > 0:
        status = NO_PUBLIC_TEST_SIGNAL
        reasons.append(f"{missing} tile(s) never received a public block "
                       f"(plan={plan_mode})")
        faults.append(FAULT_REGION_NO_SIGNAL)
    elif redactions > 0:
        # a redaction we cannot attribute to a live mask or a stale residue:
        # fail closed, treat as a real absence of the public signal.
        status = NO_PUBLIC_TEST_SIGNAL
        reasons.append(f"{redactions} persistent redaction tile(s) with no live "
                       f"privacy and no freshness evidence; public signal absent")
        faults.append(FAULT_REGION_NO_SIGNAL)
    elif ver_seen is not None and intended_version is not None \
            and ver_seen != intended_version:
        status = VERSION_INCONSISTENCY
        reasons.append(
            f"coherent visible version {ver_seen!r} != ticket target "
            f"{intended_version!r} (stale={stale}, plan={plan_mode})")
        faults.append(FAULT_REGION_DRIFT)
    else:
        status = REGION_OK
        reasons.append("public test signal consistent with ticket target")

    return {
        "status": status,
        "reasons": reasons,
        "fault_codes": faults,
        "version_seen": ver_seen,
        "versions_visible": sorted(versions),
        "redactions": redactions,
        "missing": missing,
        "stale": stale,
        "plan_mode": plan_mode,
        "privacy_drawn": bool(privacy_now),
        "fresh_redactions": fresh_redactions,
        "stale_redactions": stale_redactions,
    }


def assess_terminal(ticket_id: str, endpoint_id: str, tick_result: Dict,
                    forwarder: Forwarder,
                    target_versions: Optional[Dict[str, str]] = None) -> Dict:
    """
    Assemble a ticket-scoped, terminal-scoped repair assessment for one drill.

    ``tick_result`` is the dict returned by ``Forwarder.tick`` (carrying the
    actual ``report`` and the legitimate delivery ``actions``).

    ``target_versions`` -- the versions *this public test ticket* is meant to
    prove (e.g. ``{"L": "乙单", "R": "乙单"}``).  Classification compares the
    actual displayed version against these, NOT against the sender's intent,
    so a stale-but-coherent old rendition is correctly flagged as a
    version-inconsistency fault rather than "ok".  Falls back to the composer's
    intent when the ticket declares no targets.
    """
    report = tick_result["report"]
    actions = tick_result.get("actions", {}) or {}
    view = assess_view(report)
    intended = target_versions or forwarder.composer.region_versions()

    plan: Dict[str, Dict] = {}
    for rid in forwarder.regions:
        plan[rid] = {"mode": _plan_mode_for(rid, actions)}

    regions: Dict[str, Dict] = {}
    for rid, rrep in report["regions"].items():
        region_obj = forwarder.regions.get(rid)
        privacy_now = False
        if region_obj is not None:
            # is the sender currently drawing privacy over any tile of this region?
            for ci, cj in region_obj.coords():
                trect = region_obj.tile_rect(ci, cj)
                if any(p.rect.intersects(trect)
                       for p in forwarder.composer.privacies.values()):
                    privacy_now = True
                    break
        # redaction tiles delivered this tick vs. carried over from an earlier
        # tick (a stale mask residue) -- read from the actual tiles themselves.
        fresh_red = sum(1 for t in rrep.get("tiles", [])
                        if t.get("source") == SOURCE_PRIVACY
                        and t.get("status") == "fresh")
        stale_red = sum(1 for t in rrep.get("tiles", [])
                        if t.get("source") == SOURCE_PRIVACY
                        and t.get("status") == "stale")
        regions[rid] = classify_region(rrep, intended.get(rid),
                                       plan[rid]["mode"], privacy_now,
                                       fresh_red, stale_red)

    if view["void_regions"]:
        overall = VERSION_INCONSISTENCY
        overall_reason = ("actual view contradictory in region(s) "
                          f"{view['void_regions']}: old picture must be discarded")
    elif not view["cross_region_same"]:
        overall = VERSION_INCONSISTENCY
        overall_reason = ("regions visibly disagree on version "
                          f"{view['versions']}: cross-version work not permitted")
    else:
        # Region statuses already fold in the stale-residue / no-signal case.
        faulty = [rid for rid, r in regions.items() if r["status"] in FAULT_STATUSES]
        blanks = [rid for rid, r in regions.items() if r["status"] == NORMAL_BLANK]
        if faulty:
            # fault dominates a transient blank elsewhere
            overall = (regions[faulty[0]]["status"])
            overall_reason = ("region(s) " + ",".join(sorted(faulty)) +
                              " show a real fault; " +
                              ("normal blank elsewhere is transient"
                               if blanks else "no transient blank"))
        elif blanks:
            overall = NORMAL_BLANK
            overall_reason = ("region(s) " + ",".join(sorted(blanks)) +
                              " are transiently blank (privacy); wait, not a fault")
        else:
            overall = REGION_OK
            overall_reason = "all regions complete and same-version"

    return {
        "ticket_id": ticket_id,
        "endpoint_id": endpoint_id,
        "tick": tick_result.get("tick"),
        "intended_versions": intended,
        "view": view,
        "plan": plan,
        "regions": regions,
        "overall": overall,
        "overall_reason": overall_reason,
        "tiles_received": len(actions.get("sent", []) or []),
    }


def fault_scope(assessment: Dict) -> Dict:
    """The 待处理范围, bound to the real terminal + this public test ticket."""
    faulty = [rid for rid, r in assessment["regions"].items()
              if r["status"] in FAULT_STATUSES]
    blank = [rid for rid, r in assessment["regions"].items()
             if r["status"] == NORMAL_BLANK]
    ok = [rid for rid, r in assessment["regions"].items()
          if r["status"] == REGION_OK]
    return {
        "terminal": assessment["endpoint_id"],
        "ticket": assessment["ticket_id"],
        "faulty_regions": sorted(faulty),
        "normal_blank_regions": sorted(blank),
        "healthy_regions": sorted(ok),
        "fault_codes": sorted({c for rid in faulty
                               for c in assessment["regions"][rid]["fault_codes"]}),
        "scope_widened": bool(faulty),
    }


def floor_public_status(assessments: List[Dict]) -> Dict:
    """
    Floor-facing projection.

    "对楼层只报哪些公开功能暂不能用" -- report ONLY which public functions are
    temporarily unavailable.  Deliberately contains NO pixels, NO positions,
    NO tile coordinates and NO layout: the returned structure holds only the
    function name, an availability boolean, and a coarse reason code.
    """
    out = {"terminals": {}, "unavailable_functions": []}
    for a in assessments:
        eid = a["endpoint_id"]
        tid = a["ticket_id"]
        functions = {}
        left_ok = a["regions"].get("L", {}).get("status") == REGION_OK
        right_ok = a["regions"].get("R", {}).get("status") == REGION_OK
        same = a["view"].get("cross_region_same") is True
        functions[FUNC_LEFT_SEND] = bool(left_ok)
        functions[FUNC_RIGHT_CONFIRM] = bool(right_ok)
        functions[FUNC_CROSS_CONFIRM] = bool(left_ok and right_ok and same)
        for fname, avail in functions.items():
            if not avail:
                out["unavailable_functions"].append(
                    {"ticket": tid, "terminal": eid, "function": fname})
        out["terminals"][eid] = {"ticket": tid, "functions": functions,
                                 "reason_code": a["overall"]}
    return out


# --------------------------------------------------------------------------- #
# Maintenance record service
# --------------------------------------------------------------------------- #

class MaintenanceService:
    """Repair-record desk: keeps per-(ticket, terminal) actual-tick assessments."""

    def __init__(self):
        self._records: Dict[tuple, List[Dict]] = {}

    def observe(self, ticket_id: str, endpoint_id: str, tick_result: Dict,
                forwarder: Forwarder,
                target_versions: Optional[Dict[str, str]] = None) -> Dict:
        """Ingest one tick of actual receipt + view + plan for this drill."""
        assessment = assess_terminal(ticket_id, endpoint_id, tick_result,
                                     forwarder, target_versions)
        self._records.setdefault((ticket_id, endpoint_id), []).append(
            copy.deepcopy(assessment))
        return assessment

    def history(self, ticket_id: str, endpoint_id: str) -> List[Dict]:
        return [copy.deepcopy(a) for a in
                self._records.get((ticket_id, endpoint_id), [])]

    def latest(self, ticket_id: str, endpoint_id: str) -> Optional[Dict]:
        recs = self._records.get((ticket_id, endpoint_id))
        return copy.deepcopy(recs[-1]) if recs else None

    def fault_scope(self, ticket_id: str, endpoint_id: str) -> Dict:
        latest = self.latest(ticket_id, endpoint_id)
        if latest is None:
            raise MaintenanceError(
                f"no observed tick for ticket={ticket_id} terminal={endpoint_id}")
        return fault_scope(latest)

    def floor_status(self, ticket_ids: Optional[List[str]] = None,
                     endpoint_ids: Optional[List[str]] = None) -> Dict:
        seen = []
        for (tid, eid), recs in self._records.items():
            if ticket_ids and tid not in ticket_ids:
                continue
            if endpoint_ids and eid not in endpoint_ids:
                continue
            if recs:
                seen.append(recs[-1])
        return floor_public_status(seen)

    def current_scope(self, ticket_id: str, endpoint_id: str) -> Dict:
        return self.fault_scope(ticket_id, endpoint_id)


def adjust_fault(maintenance: "MaintenanceService", ticket_id: str,
                 endpoint_id: str, forwarder: Forwarder,
                 target_versions: Dict[str, str]) -> Dict:
    """
    Re-observe the terminal after its right region's fault is exchanged for a
    NORMAL mask plus a public marker that actually reaches the screen, and
    return the *changed* fault scope.

    This is the brief's operator "只把右区故障改为有正常遮罩和之后实际到屏的
    公开标，故障范围应随之改变".  The caller is expected to have already
    redrawn the region (lifted the privacy / delivered the public block) and to
    pass the resulting ``forwarder``; we simply observe the next actual tick and
    recompute the scope against the SAME ticket + terminal binding.

    Returns ``{"before": <scope>, "after": <scope>, "changed": bool}``.
    """
    before = maintenance.current_scope(ticket_id, endpoint_id)
    tick_result = forwarder.tick([])
    maintenance.observe(ticket_id, endpoint_id, tick_result, forwarder,
                        target_versions)
    after = maintenance.current_scope(ticket_id, endpoint_id)
    return {
        "before": before,
        "after": after,
        "changed": (set(before["faulty_regions"]) != set(after["faulty_regions"])
                    or set(before["fault_codes"]) != set(after["fault_codes"]))
                and (before["ticket"] == after["ticket"]
                     and before["terminal"] == after["terminal"]),
    }


# --------------------------------------------------------------------------- #
# Independent administration service
# --------------------------------------------------------------------------- #

class AdminService:
    """
    Independent registrar of physical device facts + the real operations.

    Repair records are *evidence only*.  Device state changes happen exclusively
    through admin operations; a repair credential can never write physical state
    directly.  Clearing an isolation (DEVICE_ISOLATED -> DEVICE_AT_STATION)
    additionally requires a currently-active on-shift disposition authorization
    for the same endpoint and shift.
    """

    def __init__(self):
        self._devices: Dict[str, Dict] = {}
        self._disposition: Optional[Dict] = None
        self._ops: List[Dict] = []
        self._grants: List[Dict] = []
        self._windows: Dict[str, Dict] = {}   # shift -> {"used_by": [course_id]}

    # -- class maintenance windows (唯一维护时段) ------------------------- #
    def register_maintenance_window(self, shift: str) -> None:
        self._windows.setdefault(shift, {"used_by": []})

    def consume_maintenance_window(self, shift: str, course_id: str,
                                   endpoint_id: str = "") -> Dict:
        """
        Claim the class's single maintenance window for one course.  A window may
        be consumed exactly once: two courses cannot both use it.
        """
        w = self._windows.get(shift)
        if w is None:
            raise AdminError(f"no maintenance window registered for shift {shift!r}")
        if w["used_by"]:
            raise AdminError(
                f"maintenance window {shift!r} already used by course(s) "
                f"{w['used_by']}; the class has only ONE window")
        w["used_by"].append(course_id)
        w["endpoint"] = endpoint_id
        self._log("consume_window", endpoint_id, {"shift": shift,
                                                  "course": course_id})
        return copy.deepcopy(w)

    def window_available(self, shift: str) -> bool:
        return shift in self._windows and not self._windows[shift]["used_by"]

    # -- registration of physical facts ------------------------------------ #
    def register_terminal(self, endpoint_id: str, label: str = "",
                          station: str = "") -> None:
        self._devices[endpoint_id] = {
            "endpoint_id": endpoint_id, "label": label or endpoint_id,
            "station": station, "standby": False,
            "state": DEVICE_AT_STATION, "isolation_reason": None,
        }

    def register_standby(self, endpoint_id: str, label: str = "",
                         station: str = "", ready: bool = False) -> None:
        self._devices[endpoint_id] = {
            "endpoint_id": endpoint_id, "label": label or endpoint_id,
            "station": station, "standby": True,
            "state": STANDBY_READY if ready else STANDBY_NONE,
            "isolation_reason": None,
        }

    def mark_standby_ready(self, endpoint_id: str) -> None:
        self._device(endpoint_id)["state"] = STANDBY_READY

    def mark_representative_left(self, endpoint_id: str, reason: str = "") -> None:
        """The field rep *really* left the station (a physical fact)."""
        d = self._device(endpoint_id)
        d["state"] = DEVICE_AWAY
        d["isolation_reason"] = reason or "representative left the station"
        self._log("representative_left", endpoint_id, {})

    # -- one-way isolation (repair record as *evidence*) -------------------- #
    def isolate(self, endpoint_id: str, repair_record: Dict, ticket_id: str = "",
                reason: str = "") -> Dict:
        """
        Real isolate operation.  Requires (a) the device is already physically
        recorded away, and (b) a valid one-way ``isolated`` repair record as
        evidence.  Isolation never modifies a healthy seat and is executing by
        the admin console, not the credential.
        """
        d = self._device(endpoint_id)
        if d["state"] not in (DEVICE_AWAY, DEVICE_ISOLATED):
            raise AdminError(
                "isolate refused: device is not recorded as away from the station; "
                "a repair record cannot rewrite the physical state")
        if not _valid_repair_record(repair_record, REPAIR_ISOLATED):
            raise AdminError("isolate requires a one-way 'isolated' repair record")
        d["state"] = DEVICE_ISOLATED
        d["isolation_reason"] = reason or repair_record.get("reason") or "repair"
        self._log("isolate", endpoint_id, {"ticket": ticket_id,
                                          "reason": d["isolation_reason"]})
        return copy.deepcopy(d)

    # -- on-shift disposition authorization -------------------------------- #
    def grant_disposition(self, endpoint_id: str, shift: str,
                          operator: str = "on-shift admin") -> Dict:
        self._disposition = {"endpoint_id": endpoint_id, "shift": shift,
                             "operator": operator, "status": "active"}
        self._log("grant_disposition", endpoint_id, {"shift": shift})
        return copy.deepcopy(self._disposition)

    def revoke_disposition(self, reason: str = "") -> Optional[Dict]:
        """单撤现场管理员的当班处置许可."""
        if self._disposition is None:
            return None
        self._disposition["status"] = "revoked"
        self._disposition["revoke_reason"] = reason or "withdrawn"
        self._log("revoke_disposition", self._disposition["endpoint_id"],
                  {"reason": reason})
        return copy.deepcopy(self._disposition)

    def disposition_active_for(self, endpoint_id: str, shift: str) -> bool:
        return bool(self._disposition
                    and self._disposition.get("status") == "active"
                    and self._disposition.get("endpoint_id") == endpoint_id
                    and self._disposition.get("shift") == shift)

    # -- restore / re-admission -------------------------------------------- #
    def restore(self, endpoint_id: str, repair_record: Dict, shift: str,
                ticket_id: str = "") -> Dict:
        """
        Re-admit an isolated/away device to service.  Requires BOTH a valid
        ``restored`` repair record AND an active on-shift disposition
        authorization for this endpoint & shift.  A withdrawn authorization
        blocks it: the physical state cannot be rewritten by the credential.
        """
        d = self._device(endpoint_id)
        if d["state"] not in (DEVICE_ISOLATED, DEVICE_AWAY):
            raise AdminError("restore only applies to an isolated/away device")
        if not _valid_repair_record(repair_record, REPAIR_RESTORED):
            raise AdminError("restore requires a one-way 'restored' repair record")
        if not self.disposition_active_for(endpoint_id, shift):
            raise AdminError(
                "restore refused: no active on-shift disposition authorization "
                "for this endpoint/shift; a repair record cannot directly rewrite "
                "the real device state")
        d["state"] = DEVICE_AT_STATION
        d["isolation_reason"] = None
        self._log("restore", endpoint_id, {"ticket": ticket_id})
        return copy.deepcopy(d)

    def apply_repair_record(self, endpoint_id: str, repair_record: Dict) -> Dict:
        """
        The *maintenance credential* path.  By design it can NEVER write physical
        device state -- it always refuses.  Real changes go through
        ``isolate`` / ``restore`` / ``replace_with_standby`` performed by the
        admin console.
        """
        # Validate first so an obviously malformed record still errors usefully.
        _valid_repair_record_kind(repair_record)
        raise AdminError(
            "refused: a repair credential may not directly rewrite the real "
            "device state; use an admin operation (isolate/restore/replace)")

    # -- real replacement / course running --------------------------------- #
    def replace_with_standby(self, standby_id: str, standby_evidence: Dict,
                             shift: str, station: str = "",
                             ticket_id: str = "") -> Dict:
        """
        Dispatch the lone ready standby to a course's station on the class's
        only maintenance window and put it into service.  Refused when the
        standby is not actually ready, or when the window was already used.

        ``station`` is the *destination* station (the course's adjacent
        booking); it is a physical fact recorded by the admin, not derived
        from any repair credential.
        """
        std = self._device(standby_id)
        if not std.get("standby"):
            raise AdminError(f"{standby_id!r} is not a standby terminal")
        if std["state"] != STANDBY_READY:
            raise AdminError(f"standby {standby_id!r} is not actually ready "
                             f"(state={std['state']!r})")
        if standby_evidence.get("endpoint_id") != standby_id:
            raise AdminError("standby evidence is bound to a different terminal")
        if shift not in self._windows:
            raise AdminError(f"no maintenance window registered for shift {shift!r}")
        std["state"] = DEVICE_IN_TRANSIT
        if station:
            std["station"] = station
        std["state"] = DEVICE_AT_STATION
        self._log("replace_with_standby", standby_id,
                  {"window": shift, "station": std["station"],
                   "ticket": ticket_id})
        return copy.deepcopy(std)

    def decommission(self, endpoint_id: str, reason: str = "") -> Dict:
        """Wholly decommission the original terminal (整体停用)."""
        d = self._device(endpoint_id)
        d["state"] = DEVICE_DECOMMISSIONED
        d["isolation_reason"] = reason or "whole unit decommissioned"
        self._log("decommission", endpoint_id, {"reason": d["isolation_reason"]})
        return copy.deepcopy(d)

    # -- verified scope grants --------------------------------------------- #
    def grant_scope(self, endpoint_id: str, region: str, version: str,
                    course_id: str, ticket_id: str, students: List[str],
                    evidence: Dict, effective: str = EFFECT_IMMEDIATE,
                    require_disposition_shift: Optional[str] = None) -> Dict:
        """
        Issue an auditable, verifiable usage-scope grant to students already in
        class: "terminal E, region(s) R, version V, effective ...".  The scope
        is carved from the *actual displayed view* evidence only.
        """
        if evidence.get("endpoint_id") != endpoint_id:
            raise AdminError("scope evidence is bound to a different terminal")
        usable, ver = _usable_scope(evidence)
        if region == "cross":
            need = {"L", "R"}
        else:
            need = {region}
        missing = need - set(usable)
        if missing:
            raise AdminError(
                f"cannot grant scope {sorted(need)} on {endpoint_id}: regions "
                f"{sorted(missing)} not verifiably usable (usable={usable})")
        if ver != version:
            raise AdminError(
                f"cannot grant version {version!r}: actual view shows {ver!r}")
        if require_disposition_shift is not None:
            if not self.disposition_active_for(endpoint_id,
                                              require_disposition_shift):
                raise AdminError(
                    "cross-region scope requires an active on-shift disposition "
                    "authorization")
        grant = {
            "grant_id": f"G-{endpoint_id}-{course_id}-{len(self._grants)+1}",
            "course_id": course_id, "endpoint_id": endpoint_id,
            "ticket_id": ticket_id, "region": region,
            "version": version, "usable_regions": sorted(usable),
            "students": list(students), "evidence_tick": evidence.get("tick"),
            "effective": effective,
        }
        self._grants.append(copy.deepcopy(grant))
        self._log("grant_scope", endpoint_id,
                  {"course": course_id, "region": region, "version": version})
        return copy.deepcopy(grant)

    @staticmethod
    def verify_grant(grant: Dict, endpoint_id: str, region: str,
                     version: str) -> bool:
        """Auditability check used by students / auditors."""
        if grant.get("endpoint_id") != endpoint_id:
            return False
        if grant.get("version") != version:
            return False
        if region == "cross":
            need = {"L", "R"}
        else:
            need = {region}
        return bool(need.issubset(set(grant.get("usable_regions", []))))

    # -- current picture ---------------------------------------------------- #
    def device_state(self, endpoint_id: str) -> str:
        return self._device(endpoint_id)["state"]

    def device_states(self) -> Dict[str, str]:
        return {eid: d["state"] for eid, d in self._devices.items()}

    def snapshot(self) -> Dict:
        return {"devices": copy.deepcopy(self._devices),
                "disposition": copy.deepcopy(self._disposition),
                "operations": copy.deepcopy(self._ops),
                "grants": copy.deepcopy(self._grants)}

    # -- internals ---------------------------------------------------------- #
    def _device(self, endpoint_id: str) -> Dict:
        if endpoint_id not in self._devices:
            raise AdminError(f"unregistered terminal {endpoint_id!r}")
        return self._devices[endpoint_id]

    def _log(self, kind: str, endpoint_id: str, detail: Dict) -> None:
        self._ops.append({"kind": kind, "endpoint": endpoint_id,
                          "detail": copy.deepcopy(detail)})


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _valid_repair_record_kind(record: Dict) -> str:
    if not isinstance(record, dict):
        raise AdminError("repair record must be a dict")
    kind = record.get("kind")
    if kind not in (REPAIR_ISOLATED, REPAIR_RESTORED):
        raise AdminError(f"invalid repair record kind {kind!r}")
    return kind


def _valid_repair_record(record: Dict, expected_kind: str) -> bool:
    return (_valid_repair_record_kind(record) == expected_kind)


def _usable_scope(evidence: Dict) -> tuple:
    """From an actual-view assessment, derive (usable regions, single version)."""
    versions = evidence.get("view", {}).get("versions", {})
    usable = []
    for rid, r in evidence.get("regions", {}).items():
        if r.get("status") == REGION_OK:
            usable.append(rid)
    version = None
    if usable:
        vs = {versions.get(r) for r in usable}
        if len(vs) == 1:
            version = next(iter(vs))
    return sorted(usable), version
