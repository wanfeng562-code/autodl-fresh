"""Keep cloud power ownership and file reports bound to the selected instance ID."""
from __future__ import annotations

from time import monotonic

from .browser import ActionRejected, AutoDLConsole, Cancelled, ConsoleError, SessionExpired
from .engine import RefreshEngine
from .rental import PENDING_PHASES


def _inventory_cleanup(power, store, uuid):
    pending = store.pending()
    if not pending:
        return
    if pending.get("purpose") != "inventory" or pending.get("uuid") != uuid:
        raise ConsoleError("另有待核验的开机操作，请在实例总览核对。")
    if pending.get("phase") == "prepared":
        store.set_pending({})
    else:
        # Also handles an unacknowledged submission: require positive proof of
        # shutdown/reset or keep the journal and block any more power actions.
        try:
            power.finish_pending()
        except SessionExpired:
            raise
        except Exception as exc:
            raise ConsoleError(f"{uuid} · 关机状态仍需核验，已暂停后续操作。{exc}") from exc


def _collect_one(console, uuid, owned, collect, save, manual_access, cancel, log):
    from .inventory_ssh import InventorySSHNotReady, parse_ssh_command

    current, command, password = console.inventory_connection(uuid)
    if current.uuid != uuid or current.status != "运行中" or current.blocked_reason or (owned and not current.no_gpu):
        raise ConsoleError("实例状态或身份已变化，未开始读取文件。")
    if cancel.is_set():
        raise Cancelled("已停止核查")

    endpoint = parse_ssh_command(command) if command else None
    if not endpoint or not password:
        if manual_access is None:
            raise ConsoleError("控制台没有提供完整 SSH 登录信息。")
        supplied = manual_access(current, command)
        if not supplied:
            if cancel.is_set():
                raise Cancelled("已停止核查")
            raise ConsoleError("已取消为本台实例输入 SSH 登录信息。")
        command, password = supplied
        supplied_endpoint = parse_ssh_command(command)
        if endpoint is not None and supplied_endpoint != endpoint:
            raise ConsoleError("填写的 SSH 地址与该实例在控制台显示的地址不一致。")
    if cancel.is_set():
        raise Cancelled("已停止核查")
    deadline = monotonic() + 30
    while True:
        try:
            result = collect(current, command, password, require_identity=endpoint is None)
            break
        except InventorySSHNotReady:
            remaining = deadline - monotonic()
            if not owned or remaining <= 0:
                raise
            log(f"{uuid} · 已无卡开机，正在等待 SSH 服务启动")
            if cancel.wait(min(3, remaining)):
                raise Cancelled("已停止等待 SSH 服务") from None
            if monotonic() >= deadline:
                raise
    save(current, result)
    return result


def run_inventory(console, store, instance_ids, collect, save, cancel, log, *, manual_access=None, finished=None):
    ids = list(dict.fromkeys(instance_ids))
    if not ids or any(not isinstance(uuid, str) or not AutoDLConsole.ID_RE.fullmatch(uuid) for uuid in ids):
        raise ValueError("请选择带有效实例 ID 的核查目标。")
    summary = {"saved": 0, "partial": 0, "failed": 0, "cancelled": False, "blocked": "",
               "instances": {uuid: {"state": "not_started", "reason": "尚未核查"} for uuid in ids}}
    try:
        _run_inventory(console, store, ids, collect, save, cancel, log, manual_access, summary)
    except Cancelled:
        summary["cancelled"] = True
    except Exception as exc:
        summary["blocked"] = str(exc)
        raise
    finally:
        summary["cancelled"] |= cancel.is_set()
        if finished is not None:
            finished(summary)
    return summary


def _run_inventory(console, store, ids, collect, save, cancel, log, manual_access, summary):
    if store.read("rental-task.json", {}).get("phase") in PENDING_PHASES:
        raise ConsoleError("请先核对上次候租创建结果，再开始内容核查。")
    power = RefreshEngine(console, store, console.settings, log=log, cancel=cancel)
    pending = store.pending()
    if pending:
        if pending.get("purpose") != "inventory":
            raise ConsoleError("存在待核验的保活任务，请先在实例总览完成核验。")
        log(f"{pending['uuid']} · 正在恢复上次核查的关机核验")
        _inventory_cleanup(power, store, pending["uuid"])

    snapshot = console.scan(cancel)
    busy = {row.uuid for row in snapshot if row.no_gpu and row.status != "已关机"}
    for index, uuid in enumerate(ids, 1):
        if cancel.is_set():
            break
        log(f"核查 {index}/{len(ids)} · {uuid}")
        try:
            current = console.get(uuid)
            if current.uuid != uuid or current.blocked_reason:
                raise ConsoleError("实例身份或健康状态异常。")
            owned = current.status == "已关机"
            if owned:
                if busy - {uuid}:
                    raise ConsoleError("另有无卡实例运行中，暂时无法无卡开机。")
                try:
                    power.start_tracked(uuid, refresh_all=True, purpose="inventory")
                except ActionRejected:
                    # A known rejection is safe to clear. Uncertain requests keep their journal.
                    if store.pending().get("phase") in {"prepared", "submitted"}:
                        store.set_pending({})
                    raise
                current = console.wait(uuid, lambda row: row.status == "运行中", "核查实例无卡开机")
                if current.uuid != uuid or not current.no_gpu:
                    raise ConsoleError("未确认目标实例已无卡开机。")
                store.set_pending({**store.pending(), "power_transition_seen": True,
                                   "retention_days": current.retention_days})
            elif current.status != "运行中":
                raise ConsoleError("当前正在开关机或状态未知，请稍后重试。")
            if cancel.is_set():
                raise Cancelled("已停止核查")
            result = _collect_one(console, uuid, owned, collect, save, manual_access, cancel, log)
            summary["saved"] += 1
            if result.get("partial"):
                summary["partial"] += 1
                warning = next(iter(result.get("warnings", [])), "部分目录未读取")
                summary["instances"][uuid] = {"state": "partial", "reason": warning}
                log(f"{uuid} · 已保存部分清单 · {warning}")
            else:
                summary["instances"][uuid] = {"state": "complete", "reason": ""}
                log(f"{uuid} · 已保存完整内容清单")
        except Cancelled:
            summary["cancelled"] = True
            summary["instances"][uuid] = {"state": "not_started", "reason": "本台核查已停止"}
            break
        except SessionExpired:
            raise
        except Exception as exc:
            if cancel.is_set():
                summary["cancelled"] = True
                summary["instances"][uuid] = {"state": "not_started", "reason": "本台核查已停止"}
                break
            summary["failed"] += 1
            summary["instances"][uuid] = {"state": "failed", "reason": str(exc)}
            log(f"{uuid} · 核查失败 · {exc}")
        finally:
            _inventory_cleanup(power, store, uuid)
