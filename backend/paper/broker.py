"""Order execution for the Paper Trading tab.

OfficialSimBroker - the moomoo paper account. Every call passes env="SIMULATE" explicitly;
                    the broker refuses anything else and has no code path to REAL or to
                    unlock_trade. The account must be a US paper account of type
                    STOCK_AND_OPTION. Fail closed: before EVERY submit / cancel (cancel is
                    modify_order) the account list is re-read and the account must still be
                    TrdEnv.SIMULATE / US / STOCK_AND_OPTION; any error refuses the action.
                    Cancels and status lookups only touch orders this strategy owns (placed by
                    this broker, or found in the paper account's order list with this strategy's
                    remark and the expected contract). Verified 2026-12-17: the paper account
                    accepts XSP 0DTE option limit orders; deep OTM contracts are refused by moomoo
                    with "该订单涉及标的流动性不足，暂不支持下单". The strategy now trades SPY 0DTE
                    options, which have NOT been verified on the paper account yet.
                    Official commissions / fees are NOT queried (the gateway has no order_fee_query
                    wrapper), so they are reported as unknown (None), never as 0.
LocalSimBroker    - local matching on live OpenD quotes for when the paper account cannot be
                    used: buys fill at the current ask + slippage, sells at the bid - slippage,
                    a per-contract commission (a local ESTIMATE) is charged, the top-of-book size
                    must cover the quantity and the quoted side must carry a fresh OpenD source
                    timestamp (no fills on stale or zero-timestamp quotes).

Remarks: every strategy order carries "paper-vwap-ema9:<trade id>:<leg>" (leg E = entry,
E2 / E3 = its replacements, X<n> = n-th exit attempt). The trade row is written BEFORE the order is sent, so after a
crash / lost acknowledgement the order can be found again by its remark (reconciliation).
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable

from ..gateway.base import OpenDError
from ..ratelimit import Priority
from .calendar import ct_str
from .selector import DEFAULT_QUOTE_MAX_AGE, quote_of, side_problem

if TYPE_CHECKING:
    from ..app_state import AppState

log = logging.getLogger(__name__)

SIM_ENV = "SIMULATE"
# TIMEOUT = the submission result is unknown: keep it "pending" (fail closed), never treat it as dead
OPEN_ST = {"UNSUBMITTED", "WAITING_SUBMIT", "SUBMITTING", "SUBMITTED", "FILLED_PART", "CANCELLING_PART",
           "CANCELLING_ALL", "TIMEOUT"}
REMARK = "paper-vwap-ema9"


def mask(acc: Any) -> str:
    s = str(acc or "")
    return f"****{s[-4:]}" if s else "—"


def remark_for(trade_id: str, leg: str) -> str:
    return f"{REMARK}:{trade_id}:{leg}"


def owned_remark(remark: Any) -> bool:
    r = str(remark or "")
    return r == REMARK or r.startswith(REMARK + ":")


def is_paper_account(a: dict) -> bool:
    auth = a.get("trdmarket_auth") or []
    us = "US" in (auth if isinstance(auth, list) else str(auth))
    return a.get("trd_env") == SIM_ENV and us and a.get("sim_acc_type") == "STOCK_AND_OPTION"


class BrokerError(Exception):
    """sent=False: refused locally, nothing reached OpenD. sent=True: the request was sent and its
    outcome is unknown (the broker may have accepted it) -> the caller must reconcile."""

    def __init__(self, msg: str, sent: bool = False):
        super().__init__(msg)
        self.sent = sent


def _num(v: Any) -> float:
    try:
        x = float(v)
        return x if x == x else 0.0
    except (TypeError, ValueError):
        return 0.0


class OfficialSimBroker:
    name = "official"
    label = "moomoo 官方模拟账户"
    fees_status = "unknown"

    def __init__(self, app: "AppState"):
        self.app = app
        self.acc_id: int | None = None
        self.acc_info: dict = {}
        self.acc_error: str | None = None
        self.orders: dict[str, dict] = {}      # orders owned by this strategy only
        self._listed: list[dict] = []          # last full order list of the paper account
        self._last_poll = 0.0
        self.list_seq = 0                      # successful order-list reads, and the time of the last one
        self.list_ts = 0.0

    # ------------------------------------------------------------ account
    async def discover(self) -> None:
        try:
            accs = await self.app.client.acc_list()
        except OpenDError as e:
            self.acc_error = f"查询账户失败：{e.msg}"
            return
        cands = [a for a in accs if is_paper_account(a)]
        if not cands:
            self.acc_id = None
            self.acc_error = "未找到美股 STOCK_AND_OPTION 类型的模拟账户（TrdEnv.SIMULATE / TrdMarket.US）"
            return
        self.acc_id = int(cands[0]["acc_id"])
        self.acc_info = {"acc_id": mask(self.acc_id), "trd_env": SIM_ENV, "market": "US",
                         "sim_acc_type": cands[0].get("sim_acc_type"), "acc_type": cands[0].get("acc_type"),
                         "status": cands[0].get("acc_status")}
        self.acc_error = None

    def ready(self) -> str | None:
        if not self.app.gw.trade_ready():
            return "交易连接未就绪"
        if self.acc_id is None:
            return self.acc_error or "模拟账户尚未识别"
        return None

    async def verify(self) -> int:
        """Fail-closed check run before every submit / cancel. Returns the verified paper acc_id."""
        reason = self.ready()
        if reason:
            raise BrokerError(reason)
        acc = self.acc_id
        try:
            accs = await self.app.client.acc_list()
        except OpenDError as e:
            raise BrokerError(f"无法核验模拟账户（{e.msg}），拒绝操作") from None
        except Exception as e:  # noqa: BLE001 - anything unexpected refuses the action
            raise BrokerError(f"无法核验模拟账户（{e}），拒绝操作") from None
        match = [a for a in accs or [] if str(a.get("acc_id")) == str(acc)]
        if len(match) != 1 or not is_paper_account(match[0]):
            self.acc_id = None
            self.acc_error = f"账户 {mask(acc)} 不再是美股 STOCK_AND_OPTION 模拟账户（TrdEnv.SIMULATE），已停止使用"
            raise BrokerError(self.acc_error)
        if not isinstance(acc, int) or acc <= 0:
            raise BrokerError("模拟账户编号无效，拒绝操作")
        return acc

    async def account(self) -> dict:
        if self.acc_id is None:
            return {}
        r = await self.app.client.accinfo(env=SIM_ENV, acc_id=self.acc_id, refresh=True)
        return {"total_assets": r.get("total_assets"), "cash": r.get("cash") if r.get("cash") is not None
                else r.get("us_cash"), "power": r.get("power"), "market_val": r.get("market_val"),
                "source": "moomoo 模拟账户 accinfo_query（券商模拟盘口径）"}

    async def positions(self) -> list[dict]:
        if self.acc_id is None:
            return []
        return await self.app.client.position_list(env=SIM_ENV, acc_id=self.acc_id, refresh=True)

    # ------------------------------------------------------------- orders
    async def submit(self, code: str, side: str, qty: int, limit: float, remark: str = REMARK,
                     guard: Callable[[], str | None] | None = None) -> dict:
        """`guard` is asked after the account check, right before sending; a reason refuses the order."""
        if side not in ("BUY", "SELL"):
            raise BrokerError(f"不支持的方向 {side}")
        if not isinstance(qty, int) or qty <= 0:
            raise BrokerError(f"数量无效 {qty}")
        if not limit or limit <= 0:
            raise BrokerError(f"限价无效 {limit}")
        if not owned_remark(remark):
            raise BrokerError("订单备注不属于本策略，拒绝下单")
        acc = await self.verify()
        why = guard() if guard else None
        if why:
            raise BrokerError(why)
        try:
            resp = await self.app.client.place_order(code=code, side=side, qty=qty, price=round(limit, 2),
                                                     env=SIM_ENV, acc_id=acc, remark=remark)
        except OpenDError as e:
            raise BrokerError(e.msg, sent=True) from None
        except Exception as e:  # noqa: BLE001 - e.g. a timeout: the order may have been accepted
            raise BrokerError(str(e) or type(e).__name__, sent=True) from None
        rec = resp[0] if resp else {}
        oid = str(rec.get("order_id") or "")
        if not oid:
            raise BrokerError(f"下单未返回订单号：{resp}", sent=True)
        self.orders[oid] = {"code": code, "remark": remark, "qty": float(qty), **rec, "_t": time.time()}
        return {"order_id": oid, "raw": rec}

    def owns(self, oid: str | None, code: str | None = None) -> bool:
        o = self.orders.get(str(oid or ""))
        return bool(o) and owned_remark(o.get("remark")) and (code is None or o.get("code") == code)

    def ingest(self, rec: dict) -> None:
        oid = str(rec.get("order_id") or "")
        if oid and oid in self.orders:
            o = self.orders[oid]
            if rec.get("remark") not in (None, "") and not owned_remark(rec.get("remark")):
                return   # same id but someone else's order: never merge it
            o.update({k: v for k, v in rec.items() if v is not None})

    async def _list(self) -> list[dict]:
        if self.acc_id is None:
            raise BrokerError("模拟账户尚未识别")
        self._last_poll = time.monotonic()
        try:
            rows = await self.app.client.order_list(env=SIM_ENV, acc_id=self.acc_id, refresh=True,
                                                    priority=Priority.ORDER)
        except OpenDError as e:
            raise BrokerError(f"查询模拟账户订单失败：{e.msg}") from None
        self._listed = list(rows or [])
        self.list_seq, self.list_ts = self.list_seq + 1, time.time()
        for r in self._listed:
            self.ingest(r)
        return self._listed

    async def refresh_orders(self, force: bool = False, max_age: float = 3.2) -> None:
        # paper STOCK_AND_OPTION accounts may not push order updates: poll (order_list_query 10 / 30 s)
        if self.acc_id is None or (not force and time.monotonic() - self._last_poll < max_age):
            return
        try:
            await self._list()
        except BrokerError as e:
            log.debug("paper order poll failed: %s", e)

    async def find_by_remark(self, remark: str) -> list[dict]:
        """Orders in the paper account carrying exactly this remark. Raises BrokerError if unknown."""
        rows = await self._list()
        found = [r for r in rows if str(r.get("remark") or "") == remark]
        for r in found:
            oid = str(r.get("order_id") or "")
            if oid:
                self.orders.setdefault(oid, {"_t": time.time()}).update({k: v for k, v in r.items() if v is not None})
        return found

    async def adopt(self, oids: list[str], code: str) -> bool:
        """After a restart: accept the orders only if the paper account lists ALL of them with our remark
        and contract."""
        await self.verify()
        rows = {str(r.get("order_id")): r for r in await self._list()}
        recs = [rows.get(str(oid)) for oid in oids]
        if any(r is None or not owned_remark(r.get("remark")) or (r.get("code") and r.get("code") != code)
               for r in recs):
            return False
        for oid, rec in zip(oids, recs):
            self.orders[str(oid)] = {"code": code, **{k: v for k, v in rec.items() if v is not None},
                                     "_t": time.time()}
        return True

    async def confirm_entry(self, trade_id: str, oids: list[str], code: str) -> list[dict]:
        """Fresh broker state of every entry order of one trade. Raises BrokerError unless the verified paper
        account lists exactly these entry orders (a missing or an extra one means the state is unknown)."""
        await self.verify()
        prefix = remark_for(trade_id, "E")
        rows = {str(r.get("order_id")): r for r in await self._list()
                if str(r.get("remark") or "").startswith(prefix) and r.get("trd_env") in (None, "", SIM_ENV)}
        if set(rows) != {str(o) for o in oids}:
            raise BrokerError(f"模拟账户中的入场单（{len(rows)} 笔）与记录（{len(oids)} 笔）不一致")
        if any(not self.owns(o, code) for o in oids):
            raise BrokerError("入场单的合约或备注与记录不符")
        return [{"status": r.get("order_status"), "qty": _num(r.get("dealt_qty")),
                 "price": _num(r.get("dealt_avg_price"))} for r in rows.values()]

    def filled_qty(self, oids: list[str]) -> float:
        return sum(_num((self.orders.get(str(o)) or {}).get("dealt_qty")) for o in oids)

    # Entry orders of one trade as last seen (cached list + pushes; no request is made here).
    def _entry_rows(self, trade_id: str) -> dict[str, dict]:
        prefix = remark_for(trade_id, "E")
        return {str(r.get("order_id")): r for r in self._listed if str(r.get("remark") or "").startswith(prefix)}

    def entry_bought(self, trade_id: str, oids: list[str]) -> float:
        return max(self.filled_qty(oids), sum(_num(r.get("dealt_qty")) for r in self._entry_rows(trade_id).values()))

    def entry_oddity(self, trade_id: str, oids: list[str], qty: float) -> str | None:
        """Why the last order list does not match a held position of `qty` bought with exactly `oids`."""
        rows = self._entry_rows(trade_id)
        if set(rows) != {str(o) for o in oids}:
            return f"订单列表中有 {len(rows)} 笔入场单，记录为 {len(oids)} 笔"
        if any(r.get("order_status") in OPEN_ST for r in rows.values()):
            return "已结束的入场单重新显示为未结束"
        got = sum(_num(r.get("dealt_qty")) for r in rows.values())
        return None if got == qty else f"入场单合计成交 {got:g} 张，记录为 {qty:g} 张"

    async def status(self, oid: str) -> dict:
        if not self.owns(oid):
            return {"state": "unknown", "status": None, "qty": 0.0, "msg": "订单不属于本策略或尚未核对"}
        await self.refresh_orders()
        o = self.orders.get(oid) or {}
        st = o.get("order_status")
        filled = _num(o.get("dealt_qty"))
        px = _num(o.get("dealt_avg_price"))
        want = _num(o.get("qty"))
        if st == "FILLED_ALL" or (want > 0 and filled >= want and st not in OPEN_ST and st is not None):
            return {"state": "filled", "price": px, "qty": filled, "fees": None, "status": st, "time": ct_str()}
        if st is not None and st not in OPEN_ST:
            return {"state": "dead", "status": st, "qty": filled, "price": px, "fees": None,
                    "msg": o.get("last_err_msg")}
        return {"state": "pending", "status": st, "qty": filled, "price": px}

    async def cancel(self, oid: str, code: str | None = None) -> str | None:
        if not self.owns(oid, code):
            return f"订单 {oid} 不属于本策略，拒绝撤单"
        try:
            acc = await self.verify()
        except BrokerError as e:
            return str(e)
        try:
            await self.app.client.cancel_order(order_id=oid, env=SIM_ENV, acc_id=acc)
            return None      # accepted only: the order counts as cancelled once the order list says so
        except OpenDError as e:
            return e.msg
        except Exception as e:  # noqa: BLE001 - outcome unknown; the order list decides
            return str(e) or type(e).__name__

    def poll_soon(self) -> None:
        """Read the order list on the next status call (used after an ENTRY cancel; exits keep their pace)."""
        self._last_poll = float("-inf")


class LocalSimBroker:
    name = "local"
    label = "本地模拟撮合"
    fees_status = "local_estimate"

    def __init__(self, app: "AppState", cfg_fn):
        self.app = app
        self.cfg_fn = cfg_fn
        self.fills: dict[str, dict] = {}

    def ready(self) -> str | None:
        if self.app.gw.connection_state() != "connected":
            return "OpenD 行情未连接"
        return None

    async def account(self) -> dict:
        return {"source": "本地模拟撮合（初始资金 + 已实现盈亏，费用为本地估算）"}

    async def positions(self) -> list[dict]:
        return []

    async def submit(self, code: str, side: str, qty: int, limit: float, remark: str = REMARK,
                     guard: Callable[[], str | None] | None = None) -> dict:
        reason = self.ready() or (guard() if guard else None)
        if reason:
            raise BrokerError(reason)
        c = self.cfg_fn()
        loc = c.get("local_sim") or {}
        max_age = float(c.get("quote_max_age_sec", DEFAULT_QUOTE_MAX_AGE))
        slip = int(loc.get("slippage_ticks", 1)) * 0.01
        fee = float(loc.get("commission_per_contract", 0.65)) * qty
        try:
            recs = await self.app.client.snapshot([code], Priority.ORDER)
        except OpenDError as e:
            raise BrokerError(f"无法获取 {code} 盘口：{e.msg}") from None
        if not recs:
            raise BrokerError(f"无法获取 {code} 盘口")
        q = quote_of(recs[0])
        now = time.time()
        if side == "BUY":
            bad = side_problem(q, "ask", now, max_age) or side_problem(q, "bid", now, max_age)
            if bad:
                raise BrokerError(f"本地撮合拒绝买入：{bad}")
            if q["ask_vol"] is not None and q["ask_vol"] < qty:
                raise BrokerError(f"卖一挂单量 {q['ask_vol']:g} 不足 {qty} 张")
            px = round(q["ask"] + slip, 2)
        else:
            bad = side_problem(q, "bid", now, max_age)
            if bad:
                raise BrokerError(f"本地撮合暂时无法卖出：{bad}")
            if q["bid_vol"] is not None and q["bid_vol"] < qty:
                raise BrokerError(f"买一挂单量 {q['bid_vol']:g} 不足 {qty} 张")
            px = round(max(0.01, q["bid"] - slip), 2)
        oid = "L" + uuid.uuid4().hex[:10]
        self.fills[oid] = {"state": "filled", "price": px, "qty": float(qty), "fees": round(fee, 2),
                           "status": "FILLED_ALL", "time": ct_str(), "bid": q["bid"], "ask": q["ask"],
                           "remark": remark, "code": code, "order_id": oid}
        return {"order_id": oid, "raw": {"bid": q["bid"], "ask": q["ask"], "bid_vol": q["bid_vol"],
                                         "ask_vol": q["ask_vol"], "fill": px, "slippage": slip, "fees": fee}}

    def owns(self, oid: str | None, code: str | None = None) -> bool:
        f = self.fills.get(str(oid or ""))
        return bool(f) and (code is None or f.get("code") == code)

    async def status(self, oid: str) -> dict:
        return self.fills.get(oid) or {"state": "dead", "status": "UNKNOWN", "qty": 0.0,
                                       "msg": "本地订单不存在（程序重启前未成交）"}

    async def cancel(self, oid: str, code: str | None = None) -> str | None:
        return None

    async def find_by_remark(self, remark: str) -> list[dict]:
        return [f for f in self.fills.values() if f.get("remark") == remark]

    async def adopt(self, oids: list[str], code: str) -> bool:
        return True

    def filled_qty(self, oids: list[str]) -> float:
        return 0.0      # local orders fill at once and are never repriced

    def poll_soon(self) -> None:
        return None

    def ingest(self, rec: dict) -> None:
        return None

    async def refresh_orders(self, force: bool = False) -> None:
        return None
