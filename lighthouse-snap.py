#!/usr/bin/env python3
"""
腾讯云 Lighthouse 自动快照脚本
核心流程：检查状态 -> 清理失败快照 -> 淘汰最旧快照 -> 等待异步释放 -> 创建新快照 -> 轮询状态
"""
import os
import sys
import json
import hmac
import hashlib
import time
import socket
import fcntl
import urllib.request
import urllib.error
import datetime
from typing import Callable, Any, Optional


# ================= 基础工具 =================
def log(msg: str) -> None:
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def _get_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        log(f"[WARN] 环境变量 {name}={raw!r} 不是整数，使用默认值 {default}")
        return default


# ================= 配置文件读取区（仅敏感/低频配置） =================
SECRET_ID   = os.environ.get("SECRET_ID", "")
SECRET_KEY  = os.environ.get("SECRET_KEY", "")
INSTANCE_ID = os.environ.get("INSTANCE_ID", "")
REGION      = os.environ.get("REGION", "ap-shanghai")
WEBHOOK     = os.environ.get("WEBHOOK", "")

# 强制最少保留 2 个配额，防止误配导致删光备份
MAX_SNAP = max(2, _get_int_env("MAX_SNAP", 2))

# ================= 脚本内部调优区（频繁修改放这里） =================
HOST, SVC, VER = "lighthouse.tencentcloudapi.com", "lighthouse", "2020-03-24"
LOCK_FILE = "/tmp/lighthouse_snap.lock"

# 只管理此前缀的快照，避免误删手动快照
SNAPSHOT_PREFIX = "auto-"

DELETE_WAIT_TIMEOUT  = 120   # 单次等待删除彻底消失的超时(秒)
CREATE_WAIT_TIMEOUT  = 1800  # 等待新快照 NORMAL 的总超时(秒) = 30分钟
CREATE_POLL_INTERVAL = 10    # 初始轮询间隔(秒)，后续逐步退避至 30 秒
RETRY_MAX            = 5     # 临时故障重试次数
RETRY_BASE           = 10    # 重试退避基数(秒)


def is_managed(snap: dict) -> bool:
    """仅 auto- 前缀快照由本脚本管理，手动快照不删"""
    return str(snap.get("SnapshotName", "")).startswith(SNAPSHOT_PREFIX)


def notify(msg: str) -> None:
    log(f"[ALERT] {msg}")
    if not WEBHOOK:
        return
    try:
        body = json.dumps({"msgtype": "text", "text": {"content": msg}}).encode("utf-8")
        req = urllib.request.Request(WEBHOOK, data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as e:
        log(f"Webhook 发送失败: {e}")


def _parse_time(s: str) -> datetime.datetime:
    """稳妥解析腾讯云时间字符串；解析失败排到最后，避免被优先删除"""
    if not s:
        return datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
    try:
        t = s.strip().replace("Z", "+00:00")
        if " " in t and "T" not in t:
            t = t.replace(" ", "T", 1)
        dt = datetime.datetime.fromisoformat(t)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)


# ================= API 签名与请求 =================
def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign(action: str, payload: str) -> dict:
    ts = int(time.time())
    date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    canonical = (
        f"POST\n/\n\n"
        f"content-type:application/json\n"
        f"host:{HOST}\n\n"
        f"content-type;host\n"
        f"{hashlib.sha256(payload.encode()).hexdigest()}"
    )
    scope = f"{date}/{SVC}/tc3_request"
    sts = f"TC3-HMAC-SHA256\n{ts}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"

    sd = _hmac(("TC3" + SECRET_KEY).encode(), date)
    sk = _hmac(_hmac(sd, SVC), "tc3_request")
    sig = hmac.new(sk, sts.encode(), hashlib.sha256).hexdigest()

    return {
        "Authorization": (
            f"TC3-HMAC-SHA256 Credential={SECRET_ID}/{scope}, "
            f"SignedHeaders=content-type;host, Signature={sig}"
        ),
        "Content-Type": "application/json",
        "Host": HOST,
        "X-TC-Action": action,
        "X-TC-Version": VER,
        "X-TC-Timestamp": str(ts),
        "X-TC-Region": REGION,
    }


class FatalError(Exception):
    """不可重试的业务错误（权限不足、参数非法等）"""
    pass


def call(action: str, params: dict) -> dict:
    data = json.dumps(params)
    try:
        req = urllib.request.Request(
            f"https://{HOST}/",
            data=data.encode(),
            headers=sign(action, data),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            resp = json.load(r).get("Response", {})
    except urllib.error.HTTPError as e:
        msg = f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
        # 408/429 是临时错误，应重试
        if 400 <= e.code < 500 and e.code not in (408, 429):
            raise FatalError(msg)
        raise RuntimeError(msg)
    except (urllib.error.URLError, socket.timeout) as e:
        raise RuntimeError(f"网络异常: {e}")

    err = resp.get("Error")
    if err:
        code = err.get("Code", "")
        message = err.get("Message", "")
        msg = f"{code}: {message}"

        fatal_hints = ("AuthFailure", "UnauthorizedOperation", "InvalidParameter", "NotFound", "NotExist")
        if any(k in code or k in msg for k in fatal_hints):
            raise FatalError(msg)

        # RequestLimitExceeded 限流、配额短暂未释放等统一走重试
        raise RuntimeError(msg)

    return resp


def retry_until(name: str, fn: Callable, max_tries: int = RETRY_MAX) -> Any:
    """指数退避重试，仅捕获非 FatalError 的异常"""
    for i in range(max_tries):
        try:
            return fn()
        except FatalError:
            raise
        except Exception as e:
            if i == max_tries - 1:
                raise RuntimeError(f"{name} 重试 {max_tries} 次仍失败: {e}")
            wait = RETRY_BASE * (2 ** i)
            log(f"{name} 失败: {e}，{wait}s 后重试...")
            time.sleep(wait)


# ================= 快照查询 =================
def describe_all() -> list:
    """分页拉取该实例全部快照，避免多实例/多快照场景漏查"""
    all_snaps = []
    offset = 0
    limit = 100

    while True:
        resp = call("DescribeSnapshots", {
            "Filters": [{"Name": "instance-id", "Values": [INSTANCE_ID]}],
            "Limit": limit,
            "Offset": offset,
        })
        batch = resp.get("SnapshotSet", []) or []
        all_snaps.extend(batch)

        total = resp.get("TotalCount")
        if not batch:
            break
        if isinstance(total, int) and len(all_snaps) >= total:
            break
        if len(batch) < limit and total is None:
            break
        offset += len(batch)

    return all_snaps


def describe_by_id(snap_id: str) -> Optional[dict]:
    try:
        lst = call("DescribeSnapshots", {"SnapshotIds": [snap_id]}).get("SnapshotSet", [])
        return lst[0] if lst else None
    except FatalError as e:
        if "NotFound" in str(e) or "NotExist" in str(e):
            return None
        raise


# ================= 状态等待 =================
def wait_gone(snap_id: str, timeout: int = DELETE_WAIT_TIMEOUT) -> bool:
    """阻塞等待快照彻底消失，确保配额释放"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if not describe_by_id(snap_id):
                return True
        except Exception as e:
            log(f"查询删除状态失败(忽略并重试): {e}")
        time.sleep(3)
    return False


def wait_normal(snap_id: str) -> bool:
    """轮询直到快照进入 NORMAL 状态；超时返回 False 交由后台继续"""
    deadline = time.monotonic() + CREATE_WAIT_TIMEOUT
    interval = max(5, CREATE_POLL_INTERVAL)
    missing_count = 0

    while time.monotonic() < deadline:
        sleep_time = min(interval, max(1, deadline - time.monotonic()))
        time.sleep(sleep_time)
        interval = min(interval + 5, 30)

        try:
            snap = describe_by_id(snap_id)
        except FatalError:
            # 权限/参数类错误不能吞，直接失败
            raise
        except Exception as e:
            log(f"查询快照状态失败(忽略并继续): {e}")
            continue

        if not snap:
            missing_count += 1
            log(f"快照 {snap_id} 暂未查到 ({missing_count})")
            if missing_count >= 3:
                raise RuntimeError(f"快照 {snap_id} 不存在或已被删除")
            continue
        missing_count = 0

        state = snap.get("SnapshotState", "?")
        if state == "NORMAL":
            log(f"快照 {snap_id} 当前状态: NORMAL")
            return True
        if state in ("CREATE_FAILED", "DELETING"):
            raise RuntimeError(f"快照异常状态: {state}")

        log(f"快照 {snap_id} 当前状态: {state}")

    log(f"[WARN] 快照 {snap_id} 超过 {CREATE_WAIT_TIMEOUT / 60:g} 分钟未完成，交由后台继续。")
    return False


# ================= 核心业务 =================
def delete_one(snap_id: str) -> None:
    """删除单个快照：已不存在则跳过，DELETING 时不重复删，失败自动重试"""
    def _once():
        snap = describe_by_id(snap_id)
        if not snap:
            return

        if snap.get("SnapshotState") != "DELETING":
            try:
                call("DeleteSnapshots", {"SnapshotIds": [snap_id]})
            except FatalError as e:
                if "NotFound" in str(e) or "NotExist" in str(e):
                    return
                raise

        if not wait_gone(snap_id, DELETE_WAIT_TIMEOUT):
            raise RuntimeError("删除请求已发送，但快照未彻底消失")

    retry_until(f"删除快照 {snap_id}", _once)


def create_one() -> str:
    name = f"{SNAPSHOT_PREFIX}{datetime.datetime.now():%Y%m%d-%H%M%S}"

    def _once() -> str:
        cur = describe_all()

        # 幂等保护：接管本次已发起但响应超时的同名快照
        for snap in cur:
            if (
                snap.get("SnapshotName") == name
                and snap.get("SnapshotState") in ("CREATING", "NORMAL")
            ):
                log(f"发现已发起的同名快照 {snap['SnapshotId']}，直接接管。")
                return snap["SnapshotId"]

        # 第二道防线：仅清理本脚本的 CREATE_FAILED 死快照，释放配额
        for snap in [
            s for s in cur
            if s.get("SnapshotState") == "CREATE_FAILED" and is_managed(s)
        ]:
            log(f"发现失败快照 {snap['SnapshotId']}，尝试清理...")
            delete_one(snap["SnapshotId"])

        return call("CreateInstanceSnapshot", {
            "InstanceId": INSTANCE_ID,
            "SnapshotName": name,
        })["SnapshotId"]

    return retry_until("创建快照", _once)


# ================= 主流程 =================
def main() -> None:
    all_snaps = describe_all()

    # 有正在创建的，跳过本轮，避免并发冲突
    if any(s.get("SnapshotState") == "CREATING" for s in all_snaps):
        log("发现 CREATING 状态的快照，本轮跳过。")
        return

    # 先清理本脚本的 CREATE_FAILED 死快照，避免删完正常备份后配额仍不可用
    for snap in [
        s for s in all_snaps
        if s.get("SnapshotState") == "CREATE_FAILED" and is_managed(s)
    ]:
        log(f"发现失败快照 {snap['SnapshotId']}，先清理...")
        delete_one(snap["SnapshotId"])

    # 只统计 auto- 前缀快照，手动快照不参与淘汰
    normal_snaps = sorted(
        [
            s for s in all_snaps
            if s.get("SnapshotState") == "NORMAL" and is_managed(s)
        ],
        key=lambda s: _parse_time(s.get("CreatedTime", "")),
    )
    log(f"当前自动 NORMAL 快照 {len(normal_snaps)} 个，上限 {MAX_SNAP}")

    # 淘汰旧自动快照，保留 MAX_SNAP-1 份给新快照腾位置
    to_delete = normal_snaps[:max(0, len(normal_snaps) - (MAX_SNAP - 1))]
    for snap in to_delete:
        delete_one(snap["SnapshotId"])
        log(f"已删除旧快照: {snap['SnapshotId']}")

    new_id = create_one()
    log(f"新快照创建成功: {new_id}")
    wait_normal(new_id)
    log("任务执行完成")


# ================= 进程锁与入口 =================
def main_with_lock() -> int:
    if not all([SECRET_ID, SECRET_KEY, INSTANCE_ID]):
        log("错误: 缺少必要的环境变量 (SECRET_ID, SECRET_KEY, INSTANCE_ID)")
        return 1

    with open(LOCK_FILE, "a+") as lock_fp:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("已有任务在运行，跳过本次")
            return 0

        try:
            main()
            return 0
        except Exception as e:
            notify(f"快照任务失败: {e}")
            return 1
        finally:
            fcntl.flock(lock_fp, fcntl.LOCK_UN)


if __name__ == "__main__":
    sys.exit(main_with_lock())