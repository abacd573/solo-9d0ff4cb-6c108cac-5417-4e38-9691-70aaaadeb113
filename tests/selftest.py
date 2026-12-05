"""端到端自测（不依赖 pytest，直接 python tests/selftest.py 运行）。

覆盖：
1. 单工位正常构建：5 个步骤全部成功，产物 zip 可下载且含两个 pyc。
2. 单工位 + 语法错误：编译失败，未开工步骤撤下，终态后工位全部归还，无产物。
3. 慢编译 + 失败：已启动进程退出后才归还工位（构建耗时 >= 慢编译时长）。
4. 失败隔离：两个构建并行，失败构建不影响正常构建成功。
5. 工位调整规则：运行中不能增加，可下调，空闲时可改，非法值拒绝。
6. HTTP 路由：首页/提交/详情/API/产物下载/追加额度（成功 200，失败 404）。
7. 工位时长额度：留空不限时；并行步骤时长相加、排队不扣；运行中按实计费；
   额度耗尽后未开工步骤（含已领到工位的）先还工位再等待；加额后沿原进度续跑；
   已开工步骤超额照计；失败/结束构建不能加额重开。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.manager import (  # noqa: E402
    BuildManager,
    COMPILE_A,
    COMPILE_B,
    PACKAGE,
    PREPARE_A,
    PREPARE_B,
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


def wait_terminal(manager: BuildManager, build_id: str, timeout: float = 60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        build = manager.get_build(build_id)
        if build.state != "running":
            return build
        time.sleep(0.1)
    raise TimeoutError(f"构建 {build_id} 未在 {timeout}s 内结束")


def wait_until(predicate, timeout: float = 30.0, interval: float = 0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def fresh_manager(capacity: int) -> tuple[BuildManager, str]:
    data_dir = tempfile.mkdtemp(prefix="ci-selftest-")
    return BuildManager(data_dir=data_dir, capacity=capacity), data_dir


def test_single_workstation_success() -> None:
    print("\n=== 用例1：单工位正常构建 ===")
    manager, data_dir = fresh_manager(capacity=1)
    check("初始工位为 1", manager.get_capacity() == 1)

    build = manager.submit_build("single-ok", slow="none", broken_module="none")
    finished = wait_terminal(manager, build.id)

    check("构建成功", finished.state == "success", finished.state)
    states = {name: finished.steps[name].state for name in
              (PREPARE_A, PREPARE_B, COMPILE_A, COMPILE_B, PACKAGE)}
    check("五个步骤全部 success", all(s == "success" for s in states.values()), str(states))
    check("每步都记录了工位", all(
        finished.steps[n].slot_id is not None for n in states
    ))
    check("终态工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("活动构建计数归零", manager.snapshot()["active_builds"] == 0)

    # 两个子模块各自产生 pyc
    pyc_count = 0
    for module in ("a", "b"):
        cache = os.path.join(finished.workdir, "src", module, "__pycache__")
        pyc_count += len([f for f in os.listdir(cache) if f.endswith(".pyc")])
    check("两个 pyc 字节码文件存在", pyc_count == 2, f"pyc={pyc_count}")

    artifact = finished.artifact_path
    check("产物路径已登记", bool(artifact) and os.path.isfile(artifact))
    with zipfile.ZipFile(artifact) as zf:
        names = zf.namelist()
    check("zip 内含两份源码与两份 pyc",
          sum(n.endswith(".pyc") for n in names) == 2
          and sum(n.endswith("__init__.py") for n in names) == 2, str(names))
    shutil.rmtree(data_dir, ignore_errors=True)


def test_single_workstation_compile_failure() -> None:
    print("\n=== 用例2：单工位 + 模块A语法错误，撤下未开工步骤 ===")
    manager, data_dir = fresh_manager(capacity=1)
    build = manager.submit_build("broken-a", slow="none", broken_module="a")
    finished = wait_terminal(manager, build.id)

    check("构建状态 failed", finished.state == "failed", finished.state)
    check("prepare_a 成功（语法错误在编译期才暴露）",
          finished.steps[PREPARE_A].state == "success")
    check("compile_a failed 且退出码非 0",
          finished.steps[COMPILE_A].state == "failed"
          and finished.steps[COMPILE_A].exit_code not in (0, None),
          f"exit={finished.steps[COMPILE_A].exit_code}")
    check("compile_a 日志含 SyntaxError",
          "SyntaxError" in finished.steps[COMPILE_A].log)
    check("package 已撤下", finished.steps[PACKAGE].state == "cancelled")
    check("compile_b 已撤下", finished.steps[COMPILE_B].state == "cancelled")
    check("prepare_b 成功或撤下（取决于排队时序）",
          finished.steps[PREPARE_B].state in ("success", "cancelled"),
          finished.steps[PREPARE_B].state)
    check("无产物文件", not (finished.artifact_path and os.path.isfile(finished.artifact_path)))
    check("终态工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("活动构建计数归零", manager.snapshot()["active_builds"] == 0)

    # 撤下的步骤绝不启动子进程：没有退出码、没有工位记录
    for name in (COMPILE_B, PACKAGE):
        s = finished.steps[name]
        check(f"{name} 未启动进程", s.exit_code is None and s.slot_id is None
              and s.started_at is None)
    shutil.rmtree(data_dir, ignore_errors=True)


def test_slow_failure_slot_release() -> None:
    print("\n=== 用例3：慢编译失败，进程退出后才归还工位 ===")
    manager, data_dir = fresh_manager(capacity=1)
    t0 = time.time()
    build = manager.submit_build("slow-broken", slow="a", broken_module="a")
    seen_in_use_during = False
    while True:
        b = manager.get_build(build.id)
        if b.state != "running":
            break
        if manager.snapshot()["pool"]["in_use"] > 0:
            seen_in_use_during = True
        time.sleep(0.05)
    elapsed = time.time() - t0

    check("运行期间观察到工位占用", seen_in_use_during)
    check("慢编译子进程跑满约 3s 才退出（工位未提前归还）", elapsed >= 2.8,
          f"elapsed={elapsed:.2f}s")
    check("结束后工位归还", manager.snapshot()["pool"]["in_use"] == 0)
    check("构建 failed", b.state == "failed")
    shutil.rmtree(data_dir, ignore_errors=True)


def test_failure_isolation() -> None:
    print("\n=== 用例4：失败构建不影响其他构建（2 工位并行）===")
    manager, data_dir = fresh_manager(capacity=2)
    broken = manager.submit_build("broken-b", slow="none", broken_module="b")
    ok = manager.submit_build("ok-build", slow="none", broken_module="none")
    b1 = wait_terminal(manager, broken.id)
    b2 = wait_terminal(manager, ok.id)

    check("故障构建 failed", b1.state == "failed")
    check("正常构建 success", b2.state == "success", b2.state)
    check("正常构建产物存在", os.path.isfile(b2.artifact_path))
    check("工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)

    # 运行中调整工位被拒绝
    manager2, data_dir2 = fresh_manager(capacity=2)
    manager2.submit_build("lock-test", slow="a", broken_module="none")
    time.sleep(0.3)
    locked = False
    try:
        manager2.set_capacity(3)
    except RuntimeError:
        locked = True
    check("运行中增加工位被拒绝", locked)
    b = wait_terminal(manager2, manager2.snapshot()["builds"][0]["id"])
    manager2.set_capacity(1)
    check("空闲后可调整为 1 工位", manager2.get_capacity() == 1)
    for bad in (0, -1, 17):
        try:
            manager2.set_capacity(bad)
            valid = False
        except ValueError:
            valid = True
        check(f"非法工位值 {bad} 被拒绝", valid)
    shutil.rmtree(data_dir, ignore_errors=True)
    shutil.rmtree(data_dir2, ignore_errors=True)


def test_quota_unlimited_when_blank() -> None:
    print("\n=== 用例6a：额度留空 -> 不限额 ===")
    manager, data_dir = fresh_manager(capacity=1)
    build = manager.submit_build(
        "unlimited", slow="none", broken_module="none", budget_seconds=""
    )
    finished = wait_terminal(manager, build.id)
    q = finished.quota_snapshot()
    check("留空额度 => 不限额", q["enabled"] is False, str(q["status"]))
    check("不限时构建仍成功", finished.state == "success", finished.state)
    check("不限时也统计实耗", q["used_seconds"] > 0, f"{q['used_seconds']}s")
    check("不限时无剩余/待补额概念",
          q["remaining_seconds"] is None and q["deficit_seconds"] == 0.0)
    shutil.rmtree(data_dir, ignore_errors=True)


def test_quota_parallel_charging() -> None:
    print("\n=== 用例6b：并行步骤时长相加，排队等工位不计费 ===")
    manager, data_dir = fresh_manager(capacity=2)
    # slow=both：两个编译各约 3s。两工位下它们并行，若按时钟时间计费约 3s，
    # 但工位时长按各工位相加计费，应接近 6s。
    t0 = time.time()
    build = manager.submit_build(
        "parallel-charge", slow="both", broken_module="none", budget_seconds=100
    )
    finished = wait_terminal(manager, build.id, timeout=90.0)
    wall = time.time() - t0
    q = finished.quota_snapshot()

    check("工位并行计费：实耗明显大于墙钟且接近 2×3s",
          q["used_seconds"] >= 5.5 and q["used_seconds"] - wall >= 2.0,
          f"used={q['used_seconds']:.2f}s wall={wall:.2f}s")
    start_gap = abs(
        finished.steps[COMPILE_A].started_at - finished.steps[COMPILE_B].started_at
    )
    check("两个编译步骤确实并行开工", start_gap < 1.0, f"gap={start_gap:.2f}s")
    check("额度充足构建成功", finished.state == "success", finished.state)
    check("剩余额度 = 总额度 - 实耗",
          abs(q["remaining_seconds"] - (100 - q["used_seconds"])) < 0.01,
          f"remaining={q['remaining_seconds']}")

    # 排队不扣：4 个样例、2 工位，等工位的时间不应被计入任何步骤。
    manager2, data_dir2 = fresh_manager(capacity=1)
    builds = [
        manager2.submit_build(f"queue-{i}", slow="a", broken_module="none", budget_seconds=100)
        for i in range(2)
    ]
    for b in builds:
        wait_terminal(manager2, b.id, timeout=90.0)
    total_wall = 0.0
    total_used = 0.0
    for b in builds:
        q2 = b.quota_snapshot()
        total_used += q2["used_seconds"]
        total_wall += (b.finished_at or b.created_at) - b.created_at
    # 单工位串行：墙钟包含排队，实耗只算真正开工的步骤（每构建约 0.1s+3s）。
    check("排队时间不计入工位时长",
          total_used < total_wall, f"used={total_used:.2f}s wall={total_wall:.2f}s")
    shutil.rmtree(data_dir, ignore_errors=True)
    shutil.rmtree(data_dir2, ignore_errors=True)


def test_quota_exhaust_then_topup() -> None:
    print("\n=== 用例6c：等工位时额度耗尽 -> 归还工位等待 -> 加额续跑 ===")
    manager, data_dir = fresh_manager(capacity=1)
    # 0.5s 额度：第一个步骤跑一会就会耗光，后续步骤未开工就等加额。
    build = manager.submit_build(
        "exhaust", slow="a", broken_module="none", budget_seconds=0.5
    )
    reached = wait_until(lambda: build.to_dict()["waiting_for_quota"], timeout=30.0)
    check("额度耗尽后进入等待加额", reached)
    waiting = build.to_dict()
    check("构建仍在运行（不是失败/结束）", waiting["state"] == "running", waiting["state"])
    check("有步骤处于 budget_waiting",
          waiting["waiting_steps"] != [], str(waiting["waiting_steps"]))
    check("等待时没有占用工位（已领到也先归还）",
          manager.snapshot()["pool"]["in_use"] == 0,
          str(manager.snapshot()["pool"]))
    q = build.quota_snapshot()
    check("余额小于等于 0 且给出待补额",
          q["remaining_seconds"] <= 0 and q["topup_to_resume_seconds"] > 0,
          f"remaining={q['remaining_seconds']} need={q['topup_to_resume_seconds']}")
    used_at_wait = q["used_seconds"]

    # 等待期间确实卡住，不会自己继续。
    time.sleep(0.8)
    mid = build.to_dict()
    check("不加额则不继续开工", mid["waiting_for_quota"] and mid["state"] == "running",
          str(mid["waiting_steps"]))
    check("等待期间实耗不再增长（未开工不计费）",
          build.quota_snapshot()["used_seconds"] - used_at_wait < 0.2,
          f"delta={build.quota_snapshot()['used_seconds'] - used_at_wait:.2f}s")

    manager.add_budget(build.id, 30)
    finished = wait_terminal(manager, build.id, timeout=60.0)
    check("加额后沿原进度继续并成功", finished.state == "success", finished.state)
    q_final = finished.quota_snapshot()
    check("追加额度已计入总额度", q_final["added_budget_seconds"] == 30.0,
          str(q_final["added_budget_seconds"]))
    check("最终实耗超过初始 0.5s 额度（已开工超额照计）",
          q_final["used_seconds"] > 3.0, f"used={q_final['used_seconds']:.2f}s")
    check("已开工步骤在额度耗尽后仍照常跑完",
          finished.steps[COMPILE_A].state == "success",
          finished.steps[COMPILE_A].state)
    check("终态工位全部归还", manager.snapshot()["pool"]["in_use"] == 0)

    # 模拟“已领到工位才耗尽”：用小额度 + 极快到期，观察在用时余额变负后步骤
    # 归还工位并回到 budget_waiting（由上面的状态快照覆盖）；这里再验证结束后
    # 不能加额。
    try:
        manager.add_budget(build.id, 5)
        rejected_after_finish = False
    except RuntimeError:
        rejected_after_finish = True
    check("构建结束后追加额度被拒绝", rejected_after_finish)
    shutil.rmtree(data_dir, ignore_errors=True)


def test_quota_failed_build_cannot_topup() -> None:
    print("\n=== 用例6d：编译失败按原流程收尾，失败构建不能加额重开 ===")
    manager, data_dir = fresh_manager(capacity=1)
    build = manager.submit_build(
        "failed-quota", slow="none", broken_module="a", budget_seconds=100
    )
    finished = wait_terminal(manager, build.id)
    check("额度充足时语法错误仍按原流程失败", finished.state == "failed", finished.state)
    check("失败步骤被记录", finished.steps[COMPILE_A].state == "failed")
    check("未开工的打包步骤被撤下", finished.steps[PACKAGE].state == "cancelled")
    check("结束时统计实耗", finished.quota_snapshot()["used_seconds"] > 0)
    try:
        manager.add_budget(build.id, 100)
        allowed = True
    except RuntimeError:
        allowed = False
    check("失败构建不能加额", not allowed)
    check("失败构建状态不会被重开", manager.get_build(build.id).state == "failed")
    shutil.rmtree(data_dir, ignore_errors=True)


def test_quota_overrun_on_exhausted_started_step() -> None:
    print("\n=== 用例6e：额度在步骤运行中耗尽，已开工步骤跑完且超额照计 ===")
    manager, data_dir = fresh_manager(capacity=1)
    # 0.2s 额度，慢编译 3s：编译开工后额度很快为负，但已开工步骤必须跑完。
    build = manager.submit_build(
        "overrun", slow="a", broken_module="none", budget_seconds=0.2
    )
    # 等编译步骤开工。
    wait_until(lambda: build.steps[COMPILE_A].state == "running", timeout=30.0)
    observed_negative = wait_until(
        lambda: build.quota_snapshot()["remaining_seconds"] < 0, timeout=5.0
    )
    check("运行中余额转为负（超额）", observed_negative)
    q_mid = build.quota_snapshot()
    check("有实耗且超额", q_mid["overrun_seconds"] > 0,
          f"overrun={q_mid['overrun_seconds']}")
    # 等编译跑完、后续步骤进入等额度状态（构建仍在运行）。
    reached = wait_until(lambda: build.to_dict()["waiting_for_quota"], timeout=30.0)
    check("编译结束后后续步骤等额度", reached)
    finished = build.to_dict()
    check("已开工编译步骤照常跑完", finished["steps"][2]["state"] == "success",
          finished["steps"][2]["state"])
    check("后续步骤在等加额", finished["waiting_for_quota"],
          str(finished["waiting_steps"]))
    check("等额度时不占工位", manager.snapshot()["pool"]["in_use"] == 0)
    manager.add_budget(build.id, 20)
    finished = wait_terminal(manager, build.id, timeout=30.0)
    q = finished.quota_snapshot()
    check("加额后构建成功", finished.state == "success", finished.state)
    check("超额时长被记录", q["overrun_seconds"] >= 0.0 and q["used_seconds"] > 0.2,
          f"used={q['used_seconds']:.2f}s")
    shutil.rmtree(data_dir, ignore_errors=True)


def test_quota_release_if_exhausted_after_acquire() -> None:
    print("\n=== 用例6g：已领到工位才耗尽额度 -> 先归还工位再等加额 ===")
    manager, data_dir = fresh_manager(capacity=1)
    build = manager.submit_build(
        "acquire-then-release", slow="none", broken_module="none", budget_seconds=0.5
    )

    # 精确命中“开工前检查余额仍为正、领到工位后余额已为负”的窗口：
    # 第一次余额检查返回正数（放行去抢工位），之后返回负数（领到后必须归还）。
    real_remaining = manager._remaining_locked
    checks = {"n": 0}

    def staged_remaining(b, now=None):
        checks["n"] += 1
        if checks["n"] == 1:
            return 0.5
        return -1.0

    manager._remaining_locked = staged_remaining
    try:
        reached = wait_until(
            lambda: build.to_dict()["waiting_for_quota"],
            timeout=20.0,
        )
    finally:
        manager._remaining_locked = real_remaining

    check("命中领到工位后余额耗尽的路径",
          reached and build.quota_blocked_acquires >= 1,
          f"blocked={build.quota_blocked_acquires}")
    check("领到也先归还：等待时没有占用工位",
          manager.snapshot()["pool"]["in_use"] == 0,
          str(manager.snapshot()["pool"]))
    check("未启动子进程（无退出码、无开工时间）",
          build.steps[COMPILE_A].exit_code is None
          and build.steps[COMPILE_A].started_at is None,
          f"exit={build.steps[COMPILE_A].exit_code}")
    check("等待步骤记录为 budget_waiting",
          build.to_dict()["waiting_steps"] != [],
          str(build.to_dict()["waiting_steps"]))

    manager.add_budget(build.id, 20)
    finished = wait_terminal(manager, build.id, timeout=30.0)
    check("加额后继续跑完", finished.state == "success", finished.state)
    shutil.rmtree(data_dir, ignore_errors=True)


def test_capacity_decrease_while_running() -> None:
    print("\n=== 用例6f：额度吃紧时可少开工位（运行中下调并发）===")
    manager, data_dir = fresh_manager(capacity=2)
    b1 = manager.submit_build("cap-a", slow="a", broken_module="none")
    b2 = manager.submit_build("cap-b", slow="a", broken_module="none")
    wait_until(lambda: manager.snapshot()["pool"]["in_use"] >= 2, timeout=10.0)
    manager.set_capacity(1)
    check("运行中可下调工位总数", manager.get_capacity() == 1)
    try:
        manager.set_capacity(3)
        rejected = False
    except RuntimeError:
        rejected = True
    check("运行中不能把工位加回去", rejected)

    # 下调时已占用的两个工位允许跑完；一旦占用降到 1，就绝不再放出第二个。
    max_after_drop = 0
    dropped_below_two = False
    deadline = time.time() + 20.0
    while time.time() < deadline:
        in_use = manager.snapshot()["pool"]["in_use"]
        if in_use < 2:
            dropped_below_two = True
        if dropped_below_two:
            max_after_drop = max(max_after_drop, in_use)
        if manager.snapshot()["active_builds"] == 0:
            break
        time.sleep(0.02)
    wait_terminal(manager, b1.id, timeout=20.0)
    wait_terminal(manager, b2.id, timeout=20.0)
    check("下调后新工位不超过新容量", dropped_below_two and max_after_drop <= 1,
          f"max_after_drop={max_after_drop}")
    shutil.rmtree(data_dir, ignore_errors=True)


def test_http_routes() -> None:
    print("\n=== 用例5：HTTP 路由与产物下载 ===")
    data_dir = tempfile.mkdtemp(prefix="ci-http-")
    app = create_app(data_dir=data_dir, initial_capacity=1)
    client = app.test_client()

    resp = client.get("/")
    check("首页 200", resp.status_code == 200)

    resp = client.post("/builds", data={"name": "web-ok", "slow": "none",
                                        "broken_module": "none"})
    check("提交构建后 302 跳转", resp.status_code == 302)
    build_id = resp.headers["Location"].rstrip("/").split("/")[-1]

    manager = app.config["MANAGER"]
    finished = wait_terminal(manager, build_id)
    check("HTTP 提交的构建成功", finished.state == "success")

    resp = client.get(f"/builds/{build_id}")
    check("详情页 200", resp.status_code == 200)
    resp = client.get("/api/state")
    check("状态 API 200 且含工位快照",
          resp.status_code == 200 and resp.get_json()["pool"]["capacity"] == 1)
    resp = client.get(f"/builds/{build_id}/artifact")
    check("成功产物可下载", resp.status_code == 200
          and resp.headers["Content-Type"] == "application/zip")

    # 失败构建的产物 404
    bad = manager.submit_build("web-bad", slow="none", broken_module="a")
    wait_terminal(manager, bad.id)
    resp = client.get(f"/builds/{bad.id}/artifact")
    check("失败构建无产物下载（404）", resp.status_code == 404)
    resp = client.get("/builds/nonexistent")
    check("未知构建 404", resp.status_code == 404)

    # 非法表单 400
    resp = client.post("/builds", data={"name": "x", "slow": "nope",
                                        "broken_module": "none"})
    check("非法参数返回 400", resp.status_code == 400)

    # 额度表单：非法秒数 400。
    resp = client.post("/builds", data={"name": "x", "slow": "none",
                                        "broken_module": "none",
                                        "budget_seconds": "abc"})
    check("非法额度值返回 400", resp.status_code == 400)
    resp = client.post("/builds", data={"name": "x", "slow": "none",
                                        "broken_module": "none",
                                        "budget_seconds": "-3"})
    check("负额度返回 400", resp.status_code == 400)

    # 提交带额度的构建，等额度耗尽后通过网页表单加额续跑。
    resp = client.post("/builds", data={"name": "quota-web", "slow": "a",
                                        "broken_module": "none",
                                        "budget_seconds": "0.3"})
    quota_id = resp.headers["Location"].rstrip("/").split("/")[-1]
    wait_until(lambda: manager.get_build(quota_id).to_dict()["waiting_for_quota"],
               timeout=30.0)
    resp = client.get(f"/builds/{quota_id}")
    check("详情页展示额度与待补额",
          resp.status_code == 200 and "待补额".encode() in resp.data)
    resp = client.post(f"/builds/{quota_id}/budget", data={"seconds": "20"})
    check("网页追加额度成功（302）", resp.status_code == 302)
    finished = wait_terminal(manager, quota_id, timeout=60.0)
    check("加额后续跑成功", finished.state == "success", finished.state)
    check("加额记录写入", len(finished.quota_snapshot()["additions"]) == 1)

    # API 加额：校验与 404/409。
    resp = client.post(f"/api/builds/{quota_id}/budget", json={"seconds": 5})
    check("已结束构建 API 加额返回 409", resp.status_code == 409)
    resp = client.post("/api/builds/nonexistent/budget", json={"seconds": 5})
    check("未知构建 API 加额返回 404", resp.status_code == 404)
    resp = client.post(f"/api/builds/{quota_id}/budget", json={"seconds": 0})
    check("追加非正额度返回 400", resp.status_code == 400)

    shutil.rmtree(data_dir, ignore_errors=True)


def main() -> int:
    test_single_workstation_success()
    test_single_workstation_compile_failure()
    test_slow_failure_slot_release()
    test_failure_isolation()
    test_quota_unlimited_when_blank()
    test_quota_parallel_charging()
    test_quota_exhaust_then_topup()
    test_quota_failed_build_cannot_topup()
    test_quota_overrun_on_exhausted_started_step()
    test_quota_release_if_exhausted_after_acquire()
    test_capacity_decrease_while_running()
    test_http_routes()

    total = len(RESULTS)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n===== 自测结果：{passed}/{total} 通过 =====")
    failed = [name for name, ok, _ in RESULTS if not ok]
    if failed:
        print("失败项：")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
