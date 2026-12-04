"""Reserve at most one new instance or prepaid order per user-authorized task."""
from dataclasses import asdict, dataclass
import time

from .browser import ActionRejected, Cancelled, ConsoleError, InventoryUnavailable, SessionExpired
from .models import now
from .rental import PENDING_PHASES, StockLost


@dataclass(frozen=True)
class NewRentalOptions:
    interval_seconds: int = 1
    max_minutes: int = 120


def check_new_rental_available(store):
    if store.pending():
        raise ConsoleError("请先核验上次保活或内容核查的关机结果。")
    if store.read("rental-task.json", {}).get("phase") in PENDING_PHASES:
        raise ConsoleError("请先核对上一次租用的结果。")


def run_new_rental(adapter, store, config, options, cancel, updated, *, clock=time.monotonic):
    check_new_rental_available(store)
    task = {"kind": "new", "started_at": now().isoformat(), "attempts": 0, "target_uuid": "",
            "options": asdict(options), "configuration": config.summary()}

    def save(phase, message, **fields):
        task.update(fields, phase=phase, message=message, updated_at=now().isoformat())
        store.write("rental-task.json", task)
        updated(dict(task))

    save("monitoring", "正在检查新实例库存")
    deadline = clock() + options.max_minutes * 60
    consecutive_errors = 0
    try:
        while clock() < deadline:
            if cancel.is_set():
                raise Cancelled("已停止候租，未提交新订单。")
            delay = options.interval_seconds
            task["attempts"] += 1
            try:
                offer = adapter.find_host(config, refresh=task["attempts"] > 1)
                if not offer:
                    consecutive_errors = 0
                    save("monitoring", f"第 {task['attempts']} 次检查，暂无符合配置的主机")
                else:
                    configured = adapter.configure_host(offer, config) or config
                    if cancel.is_set() or clock() >= deadline:
                        break
                    order = adapter.submit_new(
                        offer, configured, lambda: save("submitted", "正在提交新实例，请在收到结果前勿重复下单"),
                    )
                    if config.charge == "payg":
                        save("completed", f"平台已受理创建并开机 · {order}", target_uuid=order)
                    else:
                        save("order_ready", f"包期订单已生成 · {order} · 等待你在 AutoDL 确认付款", order_id=order)
                    break
            except StockLost as exc:
                consecutive_errors = 0
                save("monitoring", f"{exc}，继续候租")
            except InventoryUnavailable as exc:
                if task["phase"] == "submitted":
                    raise
                consecutive_errors += 1
                delay = max(delay, min(30, 2 ** min(consecutive_errors - 1, 5)))
                save("monitoring", f"{exc}，{delay} 秒后重试")
            cancel.wait(min(delay, max(0, deadline - clock())))
        if task["phase"] == "monitoring":
            save("cancelled" if cancel.is_set() else "expired",
                 "已停止候租，未提交新订单。" if cancel.is_set() else "已到最长候租时间，未提交新订单。")
    except (Cancelled, ActionRejected) as exc:
        save("cancelled" if isinstance(exc, Cancelled) else "failed", str(exc))
    except Exception as exc:
        uncertain = task["phase"] == "submitted"
        detail = ("提交已开始，结果未确认。请先在 AutoDL 核对实例与订单，再解除暂停。"
                  if uncertain else str(exc) if isinstance(exc, ConsoleError)
                  else "浏览器或 AutoDL 页面未能完成操作，请重开租用配置。")
        save("uncertain" if uncertain else "failed", detail)
        if isinstance(exc, SessionExpired):
            raise
    finally:
        history = store.read("rental-history.json", [])
        store.write("rental-history.json", [task, *history][:100])
    return task
