# eupho-motion

Eupho 的运动状态处理器。模块 `eupho.motion.activity` 把手机上传的运动传感文件识别成步行、骑行、乘车等运动片段。

**状态（2026-12-29）：本机草稿，未推送、未部署。** 离线测试通过；还没有用真实的识别服务和真实的 Tenon、Core 验证过。

## 它做什么

1. 接收类型 `imu`、格式 `earrecorder.imu.v1`、媒体类型 `application/x-ndjson` 的文件。
2. 按文件里实测的采样率选模式，按时间戳重采样后切成 10.24 秒的窗，步长 5.12 秒：
   - 加速度和陀螺仪都在 100 Hz 左右：六轴模式，每窗 6 × 1024 点。
   - 其他情况（50 Hz，或 100 Hz 但陀螺仪缺失）：只用加速度，每窗 3 × 512 点。
3. 把窗口发给另一个组维护的 IMU 活动识别服务（`POST /v1/timeline`）。
4. 把相邻的相同结果合并成一条记录：类型 `motion`，格式 `eupho_motion.activity.v1`，依据 `inferred`。

记录内容：

| 字段 | 含义 |
| --- | --- |
| `label` | 显示用的名称：步行、上楼、下楼、慢跑、骑行、静止、乘车 |
| `activity` | 对应的英文标识 |
| `confidence` | 这一段内该状态的平均单窗概率 |
| `windows` | 这一段由多少个窗合并而成 |
| `position` | 手机携带位置，不确定时省略 |
| `model` | 识别服务报告的模型版本 |

识别结果为「未知」的时段不写记录。

## 数据会离开服务器

**加速度数据（100 Hz 的文件还有陀螺仪数据）会发送到管理员配置的识别服务。** 不发送磁力计、账号或设备信息，也不发送绝对时间（只发相对文件开头的秒数）。密钥本身不上线：每次请求发的是用密钥算出的一次性签名（HMAC-SHA256，覆盖方法、路径、时间、随机数和正文摘要）。但目前对方只提供公网明文 HTTP 入口，运动数据没有加密，只适合用合成数据做内部测试；接入真实用户数据前应改为 HTTPS 或内网地址。

## 对输入的要求

- **文件头必须写明来源系统**（`"platform": "ios"` 或 `"android"`）。iOS 和安卓的加速度符号相反，旧版手机应用的文件没有这个字段，会被打回（`unsupported-version`）。
- **加速度实测采样率不低于 45 Hz。** 旧版 25 Hz 的文件会被打回（`unsupported-rate`）。
- 采样间隔超过 0.2 秒的地方断成两段，不跨断点插值；不足 10.24 秒的段不识别。
- 文件不超过 64 MiB，加速度不超过约 11 小时。

## 配置

管理员在 Tenon 的模块启动配置里写入服务地址和密钥，两者都不进仓库：

```toml
[service]
url = "http://服务地址:端口"
key = "由识别服务的维护者分发的密钥"
```

- 没有配置时模块照常启动，但每个任务都报失败（`processor-failed`，Core 不接受自定义的失败原因），配置后可以重试。
- 配置不合法时模块不启动。
- 请求固定直连，不读代理环境变量。

## 已知限制

- 一次请求最多 96 窗（约 8 分钟）。更长的连续段分批发送，对方不在批次之间保留上下文，接缝处的结果可能和整段一起识别时不同。
- 服务出错或超时，整个任务报失败，不写半份结果。
- 模式按实测采样率选，不看文件头里的标称值。某一段缺陀螺仪时，那一段退回只用加速度。
- 一个任务只看一份文件，不读取位置或录音，不判断出行或停留。

## 开发

业务逻辑在 [modules/activity/processor.py](modules/activity/processor.py)，服务调用在 [modules/activity/service.py](modules/activity/service.py)，Tenon 入口在 [modules/activity/main.py](modules/activity/main.py)。测试只用合成数据和假的服务，不联网：

```bash
python -IB -W error -m unittest discover -s tests -v
```

运行测试的解释器需要装有 `pyproject.toml` 里 `processor` 组的 Tenon SDK。包结构来自 eupho-package-template。
