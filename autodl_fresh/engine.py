from __future__ import annotations

import threading
from functools import partial

from .browser import ActionRejected, Cancelled, ConsoleError, InstanceChanged, reset_verified
from .models import RunReport, now
from .storage import Settings, Store


class RefreshEngine:
    def __init__(self, console, store: Store, settings: Settings, log=None, changed=None, cancel=None):
        self.console = console
        self.store = store
        self.settings = settings
        self.log = log or (lambda _: None)
        self.changed = changed or (lambda _: None)
        self.cancel = cancel or threading.Event()

    def _mark_prepared(self, current, *, refresh_all, purpose=None):
        if self.cancel.is_set():
            raise Cancelled("已在提交无卡开机前停止")
        self.store.set_pending({
            "uuid": current.uuid, "phase": "prepared", "created_at": now().isoformat(),
            "before_seconds": current.remaining_seconds, "retention_days": 15, "refresh_all": refresh_all,
            **({"purpose": purpose} if purpose else {}),
        })

    def _mark_accepted(self):
        pending = self.store.pending()
        pending["phase"] = "accepted"
        self.store.set_pending(pending)

    def _mark_submitted(self):
        if self.cancel.is_set():
            raise Cancelled("已在提交无卡开机前停止")
        pending = self.store.pending()
        pending["phase"] = "submitted"
        self.store.set_pending(pending)
        self.log(f"{pending['uuid']}：尝试提交无卡开机确认")

    def start_tracked(self, uuid, *, refresh_all, purpose=None):
        self.console.start_no_gpu(
            uuid, self._mark_accepted, submitted=self._mark_submitted, refresh_all=refresh_all,
            prepared=partial(self._mark_prepared, refresh_all=refresh_all, purpose=purpose),
        )

    def finish_pending(self):
        pending = self.store.pending()
        if not pending:
            return None
        uuid = pending["uuid"]
        before = pending["before_seconds"]
        retention = pending.get("retention_days", 15)
        if pending["phase"] != "accepted":
            if pending["phase"] in {"intent", "submitted"}:
                current = self.console.get(uuid)
                if reset_verified(current, retention, before):
                    self.store.set_pending({})
                    return current
            raise ConsoleError(f"{uuid} 的上次开机响应未确认。请在网页核对并关机，再点“检查并刷新”核验倒计时；状态未确认前暂停后续开机。")
        # Right after the power-on acknowledgement AutoDL can still return the
        # old stopped row, even with a near-full countdown in a full refresh.
        # A genuinely increased countdown also covers manually completed recovery.
        current = self.console.wait(uuid, lambda item: (
            item.status in {"运行中", "关机中"} or (item.status == "已关机" and (
                pending.get("power_transition_seen") or reset_verified(item, retention, before)
            ))
        ), "无卡开机状态更新")
        if current.status == "运行中":
            if not current.no_gpu:
                raise ConsoleError(f"{uuid} 未显示无卡模式，暂停操作，请人工检查。")
            retention = current.retention_days
        if current.status in {"运行中", "关机中"}:
            pending.update(retention_days=retention, power_transition_seen=True)
            self.store.set_pending(pending)
        if current.status == "运行中":
            self.log(f"{uuid}：已确认无卡实例运行，正在关机")
            self.console.stop(uuid)
        # Cancellation never interrupts cleanup of an already accepted power-on.
        if current.status != "已关机":
            current = self.console.wait(uuid, lambda item: item.status == "已关机", "关机完成")
        verified = partial(
            reset_verified, retention_days=retention, before_seconds=before,
            accepted_full_refresh=bool(pending.get("refresh_all") and pending.get("power_transition_seen")),
        )
        if not verified(current):
            self.log(f"{uuid}：已确认关机，正在等待释放倒计时重置")
            current = self.console.wait(uuid, verified, "释放倒计时重置")
        self.store.set_pending({})
        self.log(f"{uuid}：刷新成功，{current.release_text.replace(chr(10), ' ')}")
        return current

    def run(self, *, preview=False, refresh_all=False) -> RunReport:
        report = RunReport(preview=preview, refresh_all=refresh_all)
        try:
            # Always populate the list first, even if a previous operation needs
            # recovery. Recovery failure is not evidence of an empty account.
            report.instances = self.console.scan(self.cancel)
            report.scan_complete = True
            report.snapshot_at = now().isoformat()
            self.changed(report)
            if preview:
                self.log("只读检查完成，未执行开关机。")
                return report
            if self.store.clear_legacy_preflight():
                self.log("已修复旧版定位失败留下的记录：该次尚未提交开机请求，可继续处理。")
            if self.store.pending().get("phase") == "prepared":
                self.log("上次任务在提交开机确认前结束，已解除未提交记录。")
                self.store.set_pending({})
            if self.store.pending():
                final = self.finish_pending()
                report.outcomes[final.uuid] = "刷新成功"
                report.instances = [final if item.uuid == final.uuid else item for item in report.instances]
            busy = [item.uuid for item in report.instances if item.no_gpu and item.status != "已关机"]
            if busy:
                raise ConsoleError(f"已有无卡实例运行或启动中（{', '.join(busy)}），本轮暂停刷新。")
            candidates = [
                (index, item) for index, item in enumerate(report.instances)
                if item.eligible(self.settings.threshold_days, refresh_all=refresh_all)
                and report.outcomes.get(item.uuid) != "刷新成功"
            ]
            if refresh_all:
                self.log("全部刷新：忽略剩余天数阈值，仅处理状态和释放倒计时均可确认的已关机按量实例。")
            self.log(f"完整检查 {len(report.instances)} 个实例，{len(candidates)} 个符合刷新条件")
            for index, instance in candidates:
                if self.cancel.is_set():
                    report.cancelled = True
                    break
                report.outcomes[instance.uuid] = "开机前检查"
                self.changed(report)
                try:
                    self.log(f"{instance.uuid}：检查无卡开机条件与确认弹窗")
                    self.start_tracked(instance.uuid, refresh_all=refresh_all)
                    final = self.finish_pending()
                    report.instances[index] = final
                    report.outcomes[instance.uuid] = "刷新成功"
                    self.changed(report)
                except InstanceChanged as exc:
                    current = exc.current
                    report.instances[index] = current
                    report.outcomes[current.uuid] = "状态已变化，跳过"
                    self.changed(report)
                    if current.no_gpu and current.status != "已关机":
                        raise ConsoleError(f"{current.uuid} 已有无卡实例运行或启动中，本轮暂停刷新。") from exc
                except ActionRejected as exc:
                    if self.store.pending().get("phase") in {"prepared", "submitted"}:
                        self.store.set_pending({})
                    report.outcomes[instance.uuid] = "操作失败"
                    raise ConsoleError(str(exc)) from exc
                except Exception:
                    # Try once to stop a power-on the platform explicitly accepted.
                    # If cleanup cannot be verified, retain the journal and stop the queue.
                    if self.store.pending().get("phase") == "accepted":
                        self.log(f"{instance.uuid}：发生异常，优先尝试完成关机和核验")
                        final = self.finish_pending()
                        report.instances[index] = final
                        report.outcomes[instance.uuid] = "刷新成功"
                        self.changed(report)
                    else:
                        phase = self.store.pending().get("phase")
                        if phase == "prepared":
                            self.store.set_pending({})
                        if phase in {None, "prepared"}:
                            report.outcomes[instance.uuid] = "开机前检查失败（未提交请求）"
                        raise
        except Cancelled:
            report.cancelled = True
        except Exception as exc:
            message = str(exc)
            report.errors.append(message)
            if pending := self.store.pending():
                report.outcomes[pending["uuid"]] = "待人工检查 / 下次优先核验"
        finally:
            report.finished_at = now().isoformat()
            self.store.append_report(report)
            self.changed(report)
        return report
