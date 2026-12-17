# 腾讯云 Lighthouse 自动快照脚本

用于腾讯云轻量应用服务器（Lighthouse）的自动系统盘快照脚本。支持自动轮换、失败快照清理、异步等待与 Webhook 告警，仅依赖 Python 3 标准库。

## 功能特性

- 自动创建系统盘快照
- 仅管理 `auto-` 前缀快照，不误删手动快照
- 自动淘汰最旧快照，保持在配额内轮换
- 自动清理 `CREATE_FAILED` 失败快照释放配额
- 创建后轮询等待 `NORMAL`，默认最长 30 分钟
- 超时后交由云端后台继续，不重复创建
- 网络异常/限流自动重试
- 文件锁防止定时任务并发执行
- 支持 Webhook 失败告警
- 分页查询快照列表，兼容多快照场景

## 目录结构

```text
lighthouse-snap/
├── lighthouse-snap.py
├── lighthouse-snap.env.example
├── .gitignore
├── LICENSE
└── README.md
```

## 环境要求

- Linux / Unix（使用 `fcntl` 文件锁）
- Python 3.7+
- 腾讯云 API 密钥（建议使用 CAM 子账号并授予 Lighthouse 快照最小权限）

## 快速开始

### 1. 准备配置文件

```bash
cd /opt/lighthouse-snap
cp lighthouse-snap.env.example lighthouse-snap.env
chmod 600 lighthouse-snap.env
```

编辑 `lighthouse-snap.env`，填入真实信息：

```bash
export SECRET_ID="你的ID"
export SECRET_KEY="你的KEY"
export INSTANCE_ID="服务器ID"
export REGION="ap-shanghai"
export MAX_SNAP="2"
export WEBHOOK=""
```

### 2. 检查语法与权限

```bash
chmod 700 /opt/lighthouse-snap
chmod +x /opt/lighthouse-snap/lighthouse-snap.py
/usr/bin/python3 -m py_compile /opt/lighthouse-snap/lighthouse-snap.py
```

### 3. 运行

```bash
set -e; . /opt/lighthouse-snap/lighthouse-snap.env && /usr/bin/python3 /opt/lighthouse-snap/lighthouse-snap.py
```

## 配置说明

| 变量 | 必填 | 说明 | 默认值 |
| --- | --- | --- | --- |
| `SECRET_ID` | 是 | 腾讯云 API SecretId | 无 |
| `SECRET_KEY` | 是 | 腾讯云 API SecretKey | 无 |
| `INSTANCE_ID` | 是 | Lighthouse 实例 ID | 无 |
| `REGION` | 是 | 实例所在地域 | `ap-shanghai` |
| `MAX_SNAP` | 是 | 自动快照保留数量，最小为 2 | `2` |
| `WEBHOOK` | 否 | 失败告警 Webhook 地址 | 空 |

脚本内部调优参数位于 `lighthouse-snap.py` 顶部：

| 参数 | 说明 | 默认值 |
| --- | --- | --- |
| `SNAPSHOT_PREFIX` | 管理的快照前缀 | `auto-` |
| `DELETE_WAIT_TIMEOUT` | 等待旧快照删除超时（秒） | `120` |
| `CREATE_WAIT_TIMEOUT` | 等待新快照完成总超时（秒） | `1800`（30 分钟） |
| `CREATE_POLL_INTERVAL` | 初始轮询间隔（秒） | `10` |
| `RETRY_MAX` | 临时故障重试次数 | `5` |
| `RETRY_BASE` | 重试退避基数（秒） | `10` |
| `LOCK_FILE` | 进程锁文件路径 | `/tmp/lighthouse_snap.lock` |

## 定时任务

例如每天 `03:17` 执行：

```cron
17 3 * * * cd /opt/lighthouse-snap && . ./lighthouse-snap.env && /usr/bin/python3 lighthouse-snap.py >> /var/log/lighthouse-snap.log 2>&1
```

如果使用支持 bash 的调度器，也可以：

```cron
17 3 * * * bash -c 'source /opt/lighthouse-snap/lighthouse-snap.env && /usr/bin/python3 /opt/lighthouse-snap/lighthouse-snap.py >> /var/log/lighthouse-snap.log 2>&1'
```

外部任务超时建议设置为 **35 分钟以上**（例如 1 小时），因为脚本内部最长等待 30 分钟。

## 日志提示说明

- `已有任务在运行，跳过本次`：文件锁生效，正常跳过
- `超过 30 分钟未完成，交由后台继续`：脚本停止等待，快照由后台继续完成，不是失败
- `缺少必要的环境变量`：`.env` 未加载或变量为空
- `AuthFailure / UnauthorizedOperation`：密钥错误或 CAM 权限不足
- `RequestLimitExceeded`：接口限流，脚本会自动重试

## 注意事项

1. **保护密钥安全**：仓库只保留 `.env.example` 模板，真实 `lighthouse-snap.env` 仅在服务器本地保存并设置 `chmod 600`，不要提交或公开。
2. 建议使用 CAM 子账号并授予最小权限，不要使用主账号根密钥。
3. 手动快照不要以 `auto-` 开头，否则会被纳入自动轮换。
4. 腾讯云 Lighthouse 免费快照配额按地域计算，通常为 `实例数 × 2`，最多 20 个，手动快照也占配额。
5. 日志出现“超过 30 分钟未完成，交由后台继续”是正常提示，不代表失败，稍后在控制台确认快照状态即可。
6. 删除快照不可逆，建议先在测试实例验证。
7. 仅支持 Linux / Unix 环境。

## License

MIT License

## 免责声明

本项目按“现状”提供，不附带任何明示或暗示的担保。使用前请自行评估风险，因使用本脚本造成的数据丢失或费用问题由使用者自行承担。
