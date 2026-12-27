"""每周自动归档：把会话按「最后一次对话所在的周」放进两级目录。

规则（产品口径）：

- 归档是**系统行为**：目录只由这里的代码创建，没有新建目录的接口，界面也没有入口；
- 目录分两层：**周（第一层）→ 项目（第二层）**，会话挂在第二层；
- 每周日 23:00（北京时间 `Asia/Shanghai`）跑一次，把「还没归档」的会话按
  `updated_at` 落在哪一周，放进那一周里对应项目的子目录；同一周只有一个周目录、
  同一周 + 同一个项目（或「普通对话」）只有一个子目录，重跑/补跑都不会造出重复目录；
- 用户重新对话（新的一轮用户消息）时，会话由 `_prepare_turn` 移出归档、回到活跃列表。

时间计算单独提成纯函数（`week_period` / `next_run_at` / `last_run_at`），
这样定时逻辑不依赖进程时钟也能测：周日晚 23:00 这个边界最容易错一天。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("portico.api.v1")

#: 归档时区：需求写死北京时间。用 IANA 名字而不是固定 +08:00，夏令时/历史偏移由库负责。
SHANGHAI = ZoneInfo("Asia/Shanghai")

#: 默认周日（`date.weekday()`：周一 0 … 周日 6）。
DEFAULT_WEEKDAY = 6
#: 默认 23 点。
DEFAULT_HOUR = 23

#: 「上次归档时间」存在 meta KV 里，用来判断停机期间是否错过了那一周的任务。
LAST_RUN_META_KEY = "session_archive.last_run"


def to_local(moment: datetime) -> datetime:
    """把任意时区（或 naive=UTC）的时间换成北京时间。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(SHANGHAI)


def week_period(moment: datetime) -> tuple[str, str, str]:
    """返回 `(key, label, period_start)`：ISO 周 + 中文周名 + 周一日期。

    用 ISO 周（周一开始）而不是「自然月」：需求是按周归档，跨年的那一周
    （12 月底）也只有唯一一个 key，不会出现两个 2026 年目录。
    """
    local = to_local(moment)
    iso = local.isocalendar()
    key = f"{iso.year}-W{iso.week:02d}"
    label = f"{iso.year} 年第 {iso.week} 周"
    start = datetime.fromisocalendar(iso.year, iso.week, 1).date().isoformat()
    return key, label, start


def next_run_at(
    now: datetime, *, weekday: int = DEFAULT_WEEKDAY, hour: int = DEFAULT_HOUR
) -> datetime:
    """严格晚于 `now` 的下一个「周 `weekday` 的 `hour`:00（北京时间）」。"""
    local = to_local(now)
    days = (weekday - local.weekday()) % 7
    candidate = (local + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=7)
    return candidate


def last_run_at(
    now: datetime, *, weekday: int = DEFAULT_WEEKDAY, hour: int = DEFAULT_HOUR
) -> datetime:
    """不晚于 `now` 的最近一个归档时刻；用来判断「这一周的任务是不是漏了」。"""
    local = to_local(now)
    days = (local.weekday() - weekday) % 7
    candidate = (local - timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate > local:
        candidate -= timedelta(days=7)
    return candidate


def parse_moment(value: str) -> datetime:
    """解析库里存的 ISO 时间；解析不了就按「现在」处理（这一条不阻塞整次归档）。"""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return datetime.now(UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class SessionArchiveService:
    """每周归档调度器（对齐 `AutoResumeService` 的写法：startup 起任务、stop 取消）。

    - 停机期间错过的那一次，启动时补跑一次（marker 记在 meta KV 里）；
    - 正在跑的会话本轮跳过：归档只是把它挪到目录里，没必要打断正在进行的对话，
      下一周还会再归档它（它的 `updated_at` 会被这一轮刷新）；
    - 任何异常都只记日志：归档失败不该把网关带崩，也不该影响对话。
    """

    def __init__(
        self,
        plugin: Any,
        *,
        weekday: int = DEFAULT_WEEKDAY,
        hour: int = DEFAULT_HOUR,
        enabled: bool = True,
    ) -> None:
        self._plugin = plugin
        self.weekday = weekday
        self.hour = hour
        self.enabled = enabled
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    # ---------- 生命周期 ----------

    async def startup(self) -> None:
        if not self.enabled:
            LOGGER.info("每周自动归档已关闭（config.archive_enabled=false）")
            return
        self._stopping = False
        if self.missed_run():
            LOGGER.info("检测到停机期间错过了归档时刻，启动时补跑一次")
            self.run_guarded()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(task, return_exceptions=True)

    async def _loop(self) -> None:
        while not self._stopping:
            now = datetime.now(UTC)
            fire = next_run_at(now, weekday=self.weekday, hour=self.hour)
            delay = max(0.0, (fire - now).total_seconds())
            LOGGER.info("下次自动归档：%s（北京时间，%.0f 秒后）", fire.isoformat(), delay)
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            if self._stopping:
                return
            self.run_guarded()

    # ---------- 归档动作 ----------

    @property
    def _store(self) -> Any:
        store = getattr(self._plugin, "_store", None)
        return store

    def missed_run(self) -> bool:
        """上次归档时刻之后有没有漏掉一次（无 marker 的首次启动不补跑）。"""
        store = self._store
        if store is None:
            return False
        marker = store.get_meta(LAST_RUN_META_KEY)
        if not marker:
            return False
        due = last_run_at(datetime.now(UTC), weekday=self.weekday, hour=self.hour)
        return parse_moment(marker) < due

    def run_guarded(self) -> dict[str, Any] | None:
        """跑一次归档；出错只记日志（调度线程里不能抛出去，否则任务就死了）。"""
        try:
            return self.run()
        except Exception:  # noqa: BLE001 - 归档失败不影响对话
            LOGGER.exception("每周自动归档失败")
            return None

    def run(self, *, now: datetime | None = None) -> dict[str, Any]:
        """按「最后对话所在周」把未归档会话放进目录，返回统计信息。

        目录是两层的：先建这一周的周目录（第一层），再在它下面按项目建子目录
        （第二层，无项目的会话进「普通对话」），会话挂在子目录上。

        幂等：同一周重复执行只会把会话重新写进同一个目录。
        """
        store = self._store
        if store is None:
            return {"folders": 0, "weeks": 0, "sessions": 0, "pruned": 0}
        moment = now or datetime.now(UTC)
        archived_at = moment.astimezone(UTC).isoformat()
        # key（周）→ {label, period_start, projects: {scope: [session_id]}}
        weeks: dict[str, dict[str, Any]] = {}
        busy = self._busy_sessions()
        for row in store.list_unarchived_sessions():
            session_id = str(row["id"])
            if session_id in busy:
                continue
            key, label, period_start = week_period(parse_moment(str(row["updated_at"])))
            scope = str(row["project_id"] or "")
            week = weeks.setdefault(
                key, {"label": label, "period_start": period_start, "projects": {}}
            )
            week["projects"].setdefault(scope, []).append(session_id)
        project_names = {str(item["id"]): str(item["name"] or "") for item in store.list_projects()}
        archived = 0
        project_folders = 0
        for key in sorted(weeks):
            week = weeks[key]
            parent = store.create_folder(
                scope="",
                key=key,
                label=week["label"],
                period_start=week["period_start"],
            )
            for scope in sorted(week["projects"]):
                # 项目名做子目录名；项目被删了/查不到就退回 id，至少能认出来源。
                label = "普通对话" if not scope else (project_names.get(scope) or scope)
                child = store.create_folder(
                    parent_id=parent["id"],
                    scope=scope,
                    key=key,
                    label=label,
                    period_start=week["period_start"],
                )
                project_folders += 1
                archived += store.archive_sessions(
                    child["id"], week["projects"][scope], archived_at=archived_at
                )
        pruned = store.prune_empty_folders()
        store.set_meta(LAST_RUN_META_KEY, archived_at)
        if weeks:
            LOGGER.info(
                "自动归档完成：%s 个周 / %s 个项目目录 / %s 个会话（清理空目录 %s 个）",
                len(weeks),
                project_folders,
                archived,
                pruned,
            )
        # `folders` 只数第二层（项目目录），`weeks` 单独给周目录数：
        # 前者是「这轮往几个格子里放了会话」，后者是「跨了几周」。
        return {
            "folders": project_folders,
            "weeks": len(weeks),
            "sessions": archived,
            "pruned": pruned,
        }

    def _busy_sessions(self) -> set[str]:
        """正在生成（或排队等生成）的会话：这一轮跳过，别把用户正看着的对话挪走。

        `_running` 的键就是会话 id（SSE 入口与后台 runner 都往这里登记）。
        """
        running = getattr(self._plugin, "_running", None)
        if not isinstance(running, dict):
            return set()
        return {str(key) for key in running}


__all__ = [
    "DEFAULT_HOUR",
    "DEFAULT_WEEKDAY",
    "LAST_RUN_META_KEY",
    "SHANGHAI",
    "SessionArchiveService",
    "last_run_at",
    "next_run_at",
    "parse_moment",
    "to_local",
    "week_period",
]
