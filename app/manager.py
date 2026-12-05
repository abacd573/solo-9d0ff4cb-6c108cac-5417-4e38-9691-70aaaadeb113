"""共享 CI 构建编排核心。

职责：
- WorkstationPool: 有限工位资源池，获取工位可被构建取消事件打断；运行中允许
  下调容量（只减不增），以便在工位时长额度吃紧时少开并行工位、减少超额。
- BuildManager: 维护构建生命周期，每个构建一个调度线程、每个可运行步骤一个
  执行线程；准备/编译/打包三类步骤共用同一批工位。

构建步骤依赖：
    prepare_a ┐
              ├─ compile_a ┐
    prepare_b ┘            ├─ package
                 compile_b ┘

工位时长额度（可选，单位秒）：
- 提交构建时可填写，留空表示不限时。
- 计费从步骤真正开工（启动子进程）开始，到归还工位结束；并行步骤的时长相加，
  等工位/排队的时间不计费；运行中的步骤按当前时间实时计入。
- 余额耗尽时，尚未开工的步骤进入 budget_waiting，等值班员追加额度；即使已经
  领到工位，也先归还工位再等待。
- 已开工的步骤照常跑完，超出额度的时长照常计入（超额）。
- 追加额度使余额转正后，构建沿原进度继续；构建结束后（含失败）不能追加，
  失败的构建不会被加额重开。

失败语义：任一编译步骤失败 => 本次构建标记为失败，所有尚未开工的步骤撤下
（cancelled）；已经启动的子进程允许自然退出，进程退出、工位归还后构建才进入
终态；其他构建不受影响，继续竞争空闲工位。
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

# 步骤名称（同时用作 URL / 展示标识）
PREPARE_A = "prepare_a"
PREPARE_B = "prepare_b"
COMPILE_A = "compile_a"
COMPILE_B = "compile_b"
PACKAGE = "package"

STEP_ORDER = [PREPARE_A, PREPARE_B, COMPILE_A, COMPILE_B, PACKAGE]
STEP_LABELS = {
    PREPARE_A: "准备子模块 A",
    PREPARE_B: "准备子模块 B",
    COMPILE_A: "编译字节码 A",
    COMPILE_B: "编译字节码 B",
    PACKAGE: "打包产物",
}
STEP_DEPENDENCIES = {
    PREPARE_A: [],
    PREPARE_B: [],
    COMPILE_A: [PREPARE_A],
    COMPILE_B: [PREPARE_B],
    PACKAGE: [COMPILE_A, COMPILE_B],
}

# budget_waiting：依赖已满足、但本构建的工位时长额度已用尽，等待追加额度。
STEP_STATES = ("pending", "queued", "budget_waiting", "running", "success", "failed", "cancelled")
BUILD_STATES = ("running", "success", "failed")

# 子进程最长允许时间，超时按失败处理（工位仍会归还）。
STEP_TIMEOUT = int(os.environ.get("CI_STEP_TIMEOUT", "120"))

# 样例可选项。
SLOW_CHOICES = ("none", "a", "b", "both")
BROKEN_CHOICES = ("none", "a", "b")


def parse_optional_seconds(value, label: str = "工位时长额度") -> Optional[float]:
    """把表单/API 里的额度值解析为秒；空白表示未设置额度（返回 None）。"""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是秒数")
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"{label}必须是不小于 0 的有限秒数")
    return round(seconds, 3)


def parse_positive_seconds(value, label: str = "追加额度") -> float:
    seconds = parse_optional_seconds(value, label)
    if seconds is None:
        raise ValueError(f"{label}不能为空")
    if seconds <= 0:
        raise ValueError(f"{label}必须是大于 0 的秒数")
    return seconds


class WorkstationPool:
    """有限工位池，基于条件变量；支持取消事件与运行中下调容量。

    使用条件变量而非 BoundedSemaphore，是为了在构建运行中安全地把容量调低：
    已经在用的工位继续运行，新工位在占用数降到新容量之前不会被发出。
    """

    def __init__(self, capacity: int):
        self._cond = threading.Condition()
        self._capacity = capacity
        # slot_id -> build_id（仅在持锁时读写）
        self._occupants: dict[str, str] = {}
        self._next_slot = 0
        # 等待队列（FIFO）：先来先得，避免同构建步骤因抢位顺序不同而结果漂移。
        self._waiters: list[object] = []

    @property
    def capacity(self) -> int:
        with self._cond:
            return self._capacity

    @property
    def in_use(self) -> int:
        with self._cond:
            return len(self._occupants)

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "capacity": self._capacity,
                "in_use": len(self._occupants),
                # 容量可能被临时下调到低于占用数，对外不展示负数空闲。
                "available": max(0, self._capacity - len(self._occupants)),
                "occupants": [
                    {"slot": slot_id, "build_id": build_id}
                    for slot_id, build_id in sorted(self._occupants.items())
                ],
            }

    def set_capacity(self, new_capacity: int) -> None:
        """调整容量。只允许在空闲时增减；运行中由 BuildManager 保证只减不增。"""
        with self._cond:
            self._capacity = new_capacity
            self._cond.notify_all()

    def acquire(self, build_id: str, cancel_event: threading.Event) -> Optional[str]:
        """获取一个工位；返回工位编号，若等待期间构建被取消则返回 None。

        等待按 FIFO 排队；取消事件在排队期间每 100ms 检查一次。
        """
        ticket = object()
        with self._cond:
            self._waiters.append(ticket)
        try:
            while True:
                with self._cond:
                    if cancel_event.is_set():
                        return None
                    if (
                        len(self._occupants) < self._capacity
                        and self._waiters
                        and self._waiters[0] is ticket
                    ):
                        self._waiters.pop(0)
                        self._next_slot += 1
                        slot_id = f"W{self._next_slot}"
                        self._occupants[slot_id] = build_id
                        self._cond.notify_all()
                        return slot_id
                    self._cond.wait(timeout=0.1)
        finally:
            with self._cond:
                if ticket in self._waiters:
                    self._waiters.remove(ticket)
                    self._cond.notify_all()

    def release(self, slot_id: str) -> None:
        with self._cond:
            self._occupants.pop(slot_id, None)
            self._cond.notify_all()


@dataclass
class Step:
    name: str
    label: str
    dependencies: list[str]
    state: str = "pending"
    slot_id: Optional[str] = None
    exit_code: Optional[int] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    # 归还工位的时刻；计费到这一刻为止。
    released_at: Optional[float] = None
    log: str = ""

    def charged_seconds(self, now: Optional[float] = None) -> float:
        """本步骤已产生的工位时长：真正开工才算，到归还工位为止（运行中按 now）。"""
        if self.started_at is None:
            return 0.0
        end = self.released_at if self.released_at is not None else (
            now if now is not None else time.time()
        )
        return max(0.0, end - self.started_at)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "state": self.state,
            "slot_id": self.slot_id,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "released_at": self.released_at,
            "charge_seconds": round(self.charged_seconds(), 3),
            "log": self.log,
        }


@dataclass
class Build:
    id: str
    name: str
    workdir: str
    slow: str
    broken_module: str
    created_at: float
    budget_seconds: Optional[float] = None
    initial_budget_seconds: Optional[float] = None
    budget_additions: list[dict] = field(default_factory=list)
    # 已领到工位、但因额度耗尽而先归还工位的次数（用于核对“领到也要先归还”）。
    quota_blocked_acquires: int = 0
    state: str = "running"
    artifact_path: Optional[str] = None
    finished_at: Optional[float] = None
    steps: dict[str, Step] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def used_seconds(self, now: Optional[float] = None) -> float:
        now = time.time() if now is None else now
        return sum(step.charged_seconds(now) for step in self.steps.values())

    def quota_snapshot(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        used = self.used_seconds(now)
        waiting_steps = [
            name for name in STEP_ORDER
            if self.steps[name].state == "budget_waiting"
        ]
        added = sum(item["seconds"] for item in self.budget_additions)

        if self.budget_seconds is None:
            return {
                "enabled": False,
                "initial_budget_seconds": None,
                "budget_seconds": None,
                "added_budget_seconds": 0.0,
                "used_seconds": round(used, 3),
                "remaining_seconds": None,
                "deficit_seconds": 0.0,
                "topup_to_resume_seconds": 0.0,
                "overrun_seconds": 0.0,
                "waiting_for_quota": bool(waiting_steps),
                "waiting_steps": waiting_steps,
                "status": "unlimited",
                "quota_blocked_acquires": self.quota_blocked_acquires,
                "additions": [],
            }

        remaining = self.budget_seconds - used
        deficit = max(0.0, -remaining)
        overrun = max(0.0, used - self.budget_seconds)
        # 余额必须“转正”（> 0）才继续开新步骤；给出使余额最少为正的额度。
        topup_to_resume = 0.0
        if remaining <= 0:
            topup_to_resume = round(deficit + 0.001, 3)

        if self.state != "running":
            status = "finished_overrun" if overrun > 0 else "finished"
            topup_to_resume = 0.0
        elif waiting_steps:
            status = "waiting_topup"
        elif remaining <= 0:
            status = "exhausted"
        else:
            status = "ok"

        return {
            "enabled": True,
            "initial_budget_seconds": self.initial_budget_seconds,
            "budget_seconds": round(self.budget_seconds, 3),
            "added_budget_seconds": round(added, 3),
            "used_seconds": round(used, 3),
            "remaining_seconds": round(remaining, 3),
            "deficit_seconds": round(deficit, 3),
            "topup_to_resume_seconds": topup_to_resume,
            "overrun_seconds": round(overrun, 3),
            "waiting_for_quota": bool(waiting_steps),
            "waiting_steps": waiting_steps,
            "status": status,
            "quota_blocked_acquires": self.quota_blocked_acquires,
            "additions": [
                {"seconds": item["seconds"], "at": item["at"]}
                for item in self.budget_additions
            ],
        }

    def to_dict(self) -> dict:
        quota = self.quota_snapshot()
        return {
            "id": self.id,
            "name": self.name,
            "slow": self.slow,
            "broken_module": self.broken_module,
            "state": self.state,
            "artifact_path": self.artifact_path,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "steps": [self.steps[name].to_dict() for name in STEP_ORDER],
            "quota": quota,
            # 常用额度字段同时平铺，方便 API 使用。
            "budget_seconds": quota["budget_seconds"],
            "initial_budget_seconds": quota["initial_budget_seconds"],
            "used_seconds": quota["used_seconds"],
            "remaining_seconds": quota["remaining_seconds"],
            "deficit_seconds": quota["deficit_seconds"],
            "topup_to_resume_seconds": quota["topup_to_resume_seconds"],
            "overrun_seconds": quota["overrun_seconds"],
            "waiting_for_quota": quota["waiting_for_quota"],
            "waiting_steps": quota["waiting_steps"],
        }


class BuildManager:
    """构建管理器：线程安全地接受提交、调度步骤、暴露状态快照。"""

    def __init__(self, data_dir: str, capacity: int = 2, python_exe: Optional[str] = None):
        self.data_dir = data_dir
        self.workspaces_dir = os.path.join(data_dir, "workspaces")
        self.artifacts_dir = os.path.join(data_dir, "artifacts")
        os.makedirs(self.workspaces_dir, exist_ok=True)
        os.makedirs(self.artifacts_dir, exist_ok=True)

        self._lock = threading.Condition()
        self._pool = WorkstationPool(capacity)
        self._builds: dict[str, Build] = {}
        self._active = 0
        self._python_exe = python_exe or sys.executable
        # 保留最近 100 条构建记录，避免无限增长。
        self._max_history = 100

    # ------------------------------------------------------------------ 配置
    def get_capacity(self) -> int:
        return self._pool.capacity

    def has_active(self) -> bool:
        with self._lock:
            return self._active > 0

    def set_capacity(self, new_capacity: int) -> int:
        """设置工位总数。

        - 空闲时可任意增减；
        - 运行中只允许下调（少开工位以减少并行计费/超额），不允许增加；
        - 已结束步骤还在归还工位的瞬间也不允许增加。
        """
        if not isinstance(new_capacity, int) or not (1 <= new_capacity <= 16):
            raise ValueError("工位总数必须是 1-16 的整数")
        with self._lock:
            current = self._pool.capacity
            if new_capacity > current:
                if self._active > 0:
                    if self._pool.in_use > current:
                        # 下调尚未完全生效（旧工位还没腾空），此时不能借机加回。
                        raise RuntimeError("已有工位占用超过当前容量，暂不能增加工位总数")
                    raise RuntimeError("存在运行中的构建，只能下调工位总数，不能增加")
                if self._pool.in_use > 0:
                    raise RuntimeError("工位仍被占用，无法增加工位总数")
            self._pool.set_capacity(new_capacity)
            return new_capacity

    # ------------------------------------------------------------------ 提交
    def submit_build(
        self,
        name: str,
        slow: str,
        broken_module: str,
        budget_seconds=None,
        quota_seconds=None,
    ) -> Build:
        name = (name or "").strip() or f"build-{int(time.time())}"
        if len(name) > 64:
            raise ValueError("构建名称过长（最多 64 字符）")
        if slow not in SLOW_CHOICES:
            raise ValueError(f"slow 取值非法: {slow}")
        if broken_module not in BROKEN_CHOICES:
            raise ValueError(f"broken_module 取值非法: {broken_module}")

        # quota_seconds 作为别名，便于 API 调用。
        if budget_seconds is None and quota_seconds is not None:
            budget_seconds = quota_seconds
        budget = parse_optional_seconds(budget_seconds, "工位时长额度")

        build_id = uuid.uuid4().hex[:12]
        workdir = os.path.join(self.workspaces_dir, build_id)
        os.makedirs(workdir, exist_ok=True)

        build = Build(
            id=build_id,
            name=name,
            workdir=workdir,
            slow=slow,
            broken_module=broken_module,
            created_at=time.time(),
            budget_seconds=budget,
            initial_budget_seconds=budget,
        )
        for step_name in STEP_ORDER:
            build.steps[step_name] = Step(
                name=step_name,
                label=STEP_LABELS[step_name],
                dependencies=list(STEP_DEPENDENCIES[step_name]),
            )

        with self._lock:
            self._builds[build_id] = build
            self._active += 1
            self._prune_history_locked()

        threading.Thread(
            target=self._scheduler, args=(build,), name=f"scheduler-{build_id}", daemon=True
        ).start()
        return build

    def add_budget(self, build_id: str, amount_seconds) -> Build:
        """给运行中的构建追加工位时长额度，并唤醒等待额度的步骤。"""
        amount = parse_positive_seconds(amount_seconds, "追加额度")
        with self._lock:
            build = self._builds.get(build_id)
            if build is None:
                raise KeyError(build_id)
            if build.budget_seconds is None:
                raise ValueError("该构建未设置工位时长额度，无需追加")
            if build.state != "running":
                raise RuntimeError("构建已结束，不能追加额度；失败的构建不能重开")
            if build.cancel_event.is_set():
                raise RuntimeError("构建已被撤下，不能追加额度")
            build.budget_seconds = round(build.budget_seconds + amount, 3)
            build.budget_additions.append({"seconds": amount, "at": time.time()})
            self._lock.notify_all()
            return build

    def _prune_history_locked(self) -> None:
        if len(self._builds) <= self._max_history:
            return
        finished = sorted(
            (b for b in self._builds.values() if b.state != "running"),
            key=lambda b: b.finished_at or b.created_at,
        )
        overflow = len(self._builds) - self._max_history
        for old in finished[:overflow]:
            self._builds.pop(old.id, None)

    # ------------------------------------------------------------------ 状态
    def snapshot(self) -> dict:
        with self._lock:
            builds = [b.to_dict() for b in sorted(
                self._builds.values(), key=lambda b: b.created_at, reverse=True
            )]
            active = self._active
            pool = self._pool.snapshot()
        can_change = active == 0 and pool["in_use"] == 0
        return {
            "pool": pool,
            "active_builds": active,
            "can_change_capacity": can_change,
            # 运行中允许下调容量（只减不增）。
            "capacity_mode": "free" if can_change else (
                "decrease_only" if active > 0 else "locked"
            ),
            "can_decrease_capacity": pool["capacity"] > 1,
            "builds": builds,
            "slow_choices": list(SLOW_CHOICES),
            "broken_choices": list(BROKEN_CHOICES),
        }

    def get_build(self, build_id: str) -> Optional[Build]:
        with self._lock:
            return self._builds.get(build_id)

    # ------------------------------------------------------------------ 额度
    def _remaining_locked(self, build: Build, now: Optional[float] = None) -> Optional[float]:
        if build.budget_seconds is None:
            return None
        return build.budget_seconds - build.used_seconds(now)

    # ------------------------------------------------------------------ 调度
    def _scheduler(self, build: Build) -> None:
        """每个构建一个调度线程：依赖满足的步骤排队，失败则撤下未开工步骤。"""
        try:
            while True:
                with self._lock:
                    if build.state != "running":
                        break
                    to_spawn: list[str] = []
                    for step_name in STEP_ORDER:
                        step = build.steps[step_name]
                        if step.state != "pending":
                            continue
                        deps = step.dependencies
                        dep_states = [build.steps[d].state for d in deps]
                        # 依赖失败/取消 => 本步骤永远无法开工，直接撤下。
                        if any(s in ("failed", "cancelled") for s in dep_states):
                            step.state = "cancelled"
                            self._notify_all_locked()
                            continue
                        if all(s == "success" for s in dep_states):
                            step.state = "queued"
                            to_spawn.append(step_name)
                    # budget_waiting 的步骤仍在等加额，构建不能算终态。
                    running_or_queued = [
                        s for s in build.steps.values()
                        if s.state in ("running", "queued", "budget_waiting")
                    ]
                    terminal = not running_or_queued and not to_spawn
                    if terminal:
                        any_failed = any(
                            s.state in ("failed", "cancelled") for s in build.steps.values()
                        )
                        build.state = "failed" if any_failed else "success"
                        build.finished_at = time.time()
                        self._active -= 1
                        self._notify_all_locked()
                        break
                    for step_name in to_spawn:
                        thread = threading.Thread(
                            target=self._run_step,
                            args=(build, build.steps[step_name]),
                            name=f"{build.id}-{step_name}",
                            daemon=True,
                        )
                        thread.start()
                    self._lock.wait(timeout=0.5)
        finally:
            # 兜底：确保取消事件被设置，唤醒任何还在等工位的线程。
            build.cancel_event.set()

    def _notify_all_locked(self) -> None:
        # Condition 的 notify_all，调用方持锁。
        self._lock.notify_all()

    # ------------------------------------------------------------------ 执行
    def _command_for(self, build: Build, step_name: str) -> list[str]:
        workers_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workers")
        if step_name in (PREPARE_A, PREPARE_B):
            module = "a" if step_name == PREPARE_A else "b"
            broken = "1" if (
                (module == "a" and build.broken_module == "a")
                or (module == "b" and build.broken_module == "b")
            ) else "0"
            script = os.path.join(workers_dir, "prepare_worker.py")
            return [self._python_exe, script, build.workdir, module, broken]

        if step_name in (COMPILE_A, COMPILE_B):
            module = "a" if step_name == COMPILE_A else "b"
            slow = "1" if build.slow in ("both", module) else "0"
            script = os.path.join(workers_dir, "compile_worker.py")
            return [self._python_exe, script, build.workdir, module, slow]

        # package
        artifact = os.path.join(self.artifacts_dir, f"artifact_{build.id}.zip")
        build.artifact_path = artifact
        script = os.path.join(workers_dir, "package_worker.py")
        return [self._python_exe, script, build.workdir, artifact]

    def _wait_for_start_permission(self, build: Build, step: Step) -> bool:
        """等到可以开工（不限时或余额 > 0）；不可恢复时返回 False。

        等额度期间步骤为 budget_waiting，不占工位；追加额度后由 notify 唤醒，
        余额转正即返回 True，沿原进度重新抢工位。
        """
        while True:
            with self._lock:
                if build.cancel_event.is_set() or build.state != "running":
                    if step.state in ("queued", "budget_waiting"):
                        step.state = "cancelled"
                    self._notify_all_locked()
                    return False

                remaining = self._remaining_locked(build, time.time())
                if remaining is None or remaining > 0:
                    if step.state == "budget_waiting":
                        step.state = "queued"
                        self._notify_all_locked()
                    return True

                step.state = "budget_waiting"
                self._notify_all_locked()
                self._lock.wait(timeout=0.2)

    def _run_step(self, build: Build, step: Step) -> None:
        """执行单个步骤：等额度 -> 抢工位 -> 启动子进程 -> 退出后归还工位。

        额度在领到工位后才耗尽的，也先归还工位，再回到等加额状态。
        """
        while True:
            if not self._wait_for_start_permission(build, step):
                return

            slot_id = self._pool.acquire(build.id, build.cancel_event)
            if slot_id is None:
                # 等待工位期间构建已失败，该步骤未开工即撤下。
                with self._lock:
                    if step.state in ("queued", "budget_waiting"):
                        step.state = "cancelled"
                    self._lock.notify_all()
                return

            canceled = False
            blocked = False
            with self._lock:
                now = time.time()
                remaining = self._remaining_locked(build, now)
                if build.cancel_event.is_set() or build.state != "running":
                    canceled = True
                    step.state = "cancelled"
                elif remaining is not None and remaining <= 0:
                    # 已经领到工位，但额度已用尽：先归还，再等加额。
                    blocked = True
                    build.quota_blocked_acquires += 1
                    step.state = "budget_waiting"
                else:
                    step.state = "running"
                    step.slot_id = slot_id
                    step.started_at = now
                self._lock.notify_all()

            if canceled or blocked:
                self._pool.release(slot_id)
                with self._lock:
                    self._lock.notify_all()
                if canceled:
                    return
                continue

            try:
                command = self._command_for(build, step.name)
                try:
                    proc = subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        timeout=STEP_TIMEOUT,
                        check=False,
                    )
                    exit_code = proc.returncode
                    log = (proc.stdout or "") + (proc.stderr or "")
                except subprocess.TimeoutExpired as exc:
                    exit_code = -1
                    log = f"步骤超时（{STEP_TIMEOUT}s），已终止。\n"
                    log += (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                    log += (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                except OSError as exc:
                    exit_code = -1
                    log = f"无法启动子进程: {exc}\n"

                with self._lock:
                    step.exit_code = exit_code
                    step.finished_at = time.time()
                    step.log = log[-8000:]
                    if exit_code == 0:
                        step.state = "success"
                    else:
                        step.state = "failed"
                        # 编译（及任何步骤）失败：撤下本次构建，唤醒调度器与等额度步骤。
                        build.cancel_event.set()
                    self._lock.notify_all()
            finally:
                # 计费截止到归还工位；已启动的进程退出后才走到这里。
                with self._lock:
                    if step.started_at is not None and step.released_at is None:
                        step.released_at = time.time()
                    self._lock.notify_all()
                self._pool.release(slot_id)
            return
